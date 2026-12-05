# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Independent field, circuit, and receipt checks for the floating-fill solver."""

from contextlib import redirect_stderr
from copy import deepcopy
from dataclasses import replace
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

from generators.pex.field_solver import EPSILON_0_F_PER_M, Rectangle
from tools import v30_pex_sparse_schur as pex


class SparseSchurTests(unittest.TestCase):
    def test_exact_series_capacitance_with_one_factorization(self):
        # Distances in the two halves give dielectric resistances 3/4 and 1/2.
        # The floating conductor bridges no dielectric interface internally.
        tile = Rectangle('fill', 0, 2, 1, 3)
        with patch.object(pex.linalg, 'splu', wraps=pex.linalg.splu) as factor:
            result = pex.solve_floating_fill(
                [0, 1], range(6), [], [tile], [(0, 1, 2), (1, 5, 4)],
                {'bottom': 'substrate', 'top': 'drive'},
            )
        factor.assert_called_once()
        (block,), kwargs = factor.call_args
        self.assertEqual(kwargs, {'permc_spec': 'MMD_AT_PLUS_A'})
        self.assertEqual(block.format, 'csc')
        self.assertEqual(block.shape, (5, 5))
        self.assertEqual(result.terminals, ('drive', 'substrate'))
        self.assertEqual(result.floating_terminals, ('fill',))
        self.assertEqual(result.dielectric_cells, 4)
        np.testing.assert_allclose(result.matrix_F_per_m / EPSILON_0_F_PER_M,
                                   [[0.8, -0.8], [-0.8, 0.8]], rtol=1e-14)
        np.testing.assert_allclose(result.floating_potentials_V, [[0.6, 0.4]], rtol=1e-14)
        self.assertLess(np.max(np.abs(result.floating_charges_F_per_m)), EPSILON_0_F_PER_M * 1e-12)

    def test_invalid_inputs_fail_closed(self):
        x = y = range(8)
        signal = Rectangle('signal', 1, 2, 3, 4)
        tile = Rectangle('tile', 4, 2, 5, 4)
        dielectric = [(0, 7, 2.5)]
        cases = {
            'fewer_than_two_terminals': ([], []),
            'signal_overlap': ([signal, Rectangle('other', 2, 2, 4, 4)], []),
            'fill_overlap': ([signal], [tile, Rectangle('other', 4, 3, 5, 5)]),
            'signal_fill_overlap': ([signal], [Rectangle('tile', 2, 2, 4, 4)]),
            'corner_contact': ([signal], [Rectangle('tile', 3, 4, 5, 5)]),
            'face_contact': ([signal], [Rectangle('tile', 3, 2, 5, 4)]),
            'substrate_contact': ([signal], [Rectangle('tile', 4, 0, 5, 1)]),
            'nonfinite_coordinate': ([signal], [Rectangle('tile', 4, 2, float('inf'), 4)]),
            'unaligned_rectangle': ([signal], [Rectangle('tile', 4, 2.5, 5, 4)]),
            'reused_name': ([signal], [Rectangle('signal', 4, 2, 5, 4)]),
            'reused_tile_name': ([signal], [tile, Rectangle('tile', 6, 2, 7, 4)]),
        }
        for label, (signals, tiles) in cases.items():
            with self.subTest(label=label), self.assertRaises(ValueError):
                pex.solve_floating_fill(x, y, signals, tiles, dielectric)
        for bands in ([(0, 2.5, 2), (2.5, 7, 4)], [(0, 1, 2), (2, 7, 4)],
                      [(0, 6, 2)], [(0, 7, float('nan'))], [(0, 7, 0)]):
            with self.subTest(bands=bands), self.assertRaises(ValueError):
                pex.solve_floating_fill(x, y, [signal], [tile], bands)

    def test_hash_seed_independent_assembly(self):
        # Use a small asymmetric mesh so the subprocess test checks numerical
        # assembly as well as serialization, including permuted input order.
        program = '''
from tools import v30_pex_sparse_schur as p
from tools.v22_sram_tile_invariance import canonical
wires = {p.Rectangle('left', 1, 2, 2, 4), p.Rectangle('right', 5, 2, 6, 4)}
tiles = {p.Rectangle('tile1', 3, 2, 4, 4), p.Rectangle('tile2', 1, 5, 2, 6)}
s = p.solve_floating_fill(range(8), range(8), wires, tiles, [(0, 3, 2.5), (3, 7, 3.9)])
print(canonical({'matrix': s.matrix_F_per_m.tolist(), 'floating': s.floating_potentials_V.tolist()}).decode(), end='')
'''
        outputs = [
            subprocess.check_output([sys.executable, '-B', '-c', program], cwd=pex.ROOT,
                                    env=os.environ | pex.PIN_ENV | {'PYTHONHASHSEED': seed}, timeout=30)
            for seed in ('1', '42')
        ]
        self.assertEqual(outputs[0], outputs[1])

    def test_fill_footprints_and_layer_clearances(self):
        ranges = pex._fill_ranges()
        environments = pex._environments(pex.rules.load_stack())
        for route in pex.LAYERS:
            (wires, tiles), _, length, gap = pex._route_geometry(route, ranges)
            for metal in pex.LAYERS:
                with self.subTest(route=route, fill_layer=metal):
                    footprints = [(left, right) for _, layer, left, right in tiles if layer == metal]
                    self.assertEqual(len(footprints), 6 if metal == route else 7)
                    for left, right in footprints:
                        self.assertEqual(right - left, ranges[metal]['tile_nm'][0])
                        for face in (left, right, length, length + gap):
                            self.assertEqual(face % ranges[metal]['grid_nm'], 0)
                    spans = sorted(footprints + [(left, right) for _, layer, left, right in wires if layer == metal])
                    for (_, right), (next_left, _) in zip(spans, spans[1:]):
                        self.assertGreaterEqual(next_left - right, ranges[metal]['gap_nm'][0])
                    if metal != route:
                        lower, upper = sorted((environments[route], environments[metal]), key=lambda env: env.height)
                        self.assertGreater(upper.height - (lower.height + lower.thickness), 0)
                        for _, _, left, right in wires:
                            projected = [(a, b) for a, b in footprints if max(a, left) < min(b, right)]
                            self.assertEqual(projected, [(left, left + ranges[metal]['tile_nm'][0])])

    def test_accepted_refusal_control_returns_failure(self):
        error = pex.receipt_io.Regression('Negative control was accepted')
        with (TemporaryDirectory() as work, patch.object(pex, 'capture', side_effect=error),
              redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(pex.main(['capture', '--out', str(Path(work) / 'receipt'), '--run-controls']), 1)
            self.assertIn('Negative control was accepted', stderr.getvalue())


class ControlledReceiptTests(unittest.TestCase):
    def test_full_capture_is_seed_independent_and_verifies(self):
        cli = [sys.executable, '-B', str(Path(pex.__file__).resolve())]
        with TemporaryDirectory() as work:
            paths = [Path(work) / seed for seed in ('1', '42')]
            for out in paths:
                child = subprocess.run(
                    [*cli, 'capture', '--out', str(out), '--run-controls'], cwd=pex.ROOT,
                    env=os.environ | pex.PIN_ENV | {'PYTHONHASHSEED': out.name},
                    capture_output=True, text=True, timeout=600,
                )
                self.assertEqual(child.returncode, 0, child.stderr)
            for name in (pex.RECEIPT, pex.SPICE):
                self.assertEqual((paths[0] / name).read_bytes(), (paths[1] / name).read_bytes(), name)
            child = subprocess.run(
                [*cli, 'verify', '--receipt', str(paths[0])], cwd=pex.ROOT,
                env=os.environ | pex.PIN_ENV | {'PYTHONHASHSEED': '1'},
                capture_output=True, text=True, timeout=600,
            )
            self.assertEqual(child.returncode, 0, child.stderr)


class PostfillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(pex, 'solve_floating_fill', wraps=pex.solve_floating_fill) as sparse:
            cls.extraction, cls.environments, cls.record = pex._receipt()
            cls.solves = sparse.call_count
        cls.model = cls.record['extraction']
        cls.controls = pex._physical_controls(cls.extraction, cls.environments)

    def test_direct_equivalence_and_invariants_on_eight_coupons(self):
        data = self.record['coupons']['equivalence']
        self.assertEqual({(row['geometry'], row['floating_tiles']) for row in data},
                         {(mode, n) for mode in ('coplanar', 'multilayer') for n in (1, 2, 4, 8)})
        self.assertEqual(len(data), 8)
        for row in data:
            with self.subTest(mode=row['geometry'], tiles=row['floating_tiles']):
                for key in ('relative_error', 'symmetry', 'charge_conservation', 'gauss_residual', 'floating_residual'):
                    self.assertLess(row[key], 1e-12, key)
                self.assertGreaterEqual(row['min_eigenvalue_relative'], -1e-12)
                self.assertLessEqual(row['max_off_diagonal_F_per_m'], 1e-15)

    def test_variational_ordering_and_refinement(self):
        data = self.record['coupons']
        ordering = data['variational']
        self.assertLess(ordering['no_fill_F_per_m'], ordering['floating_F_per_m'])
        self.assertLess(ordering['floating_F_per_m'], ordering['grounded_F_per_m'])
        self.assertLess(ordering['mutual_no_fill_F_per_m'], ordering['mutual_floating_F_per_m'])
        rows = data['refinement']
        self.assertEqual([row['resolution'] for row in rows], [12, 16, 24])
        a, b, c = (r['C_total_F_per_m'] for r in rows)
        self.assertLess(a, b)
        self.assertLess(b, c)
        self.assertLess(abs(c - b) / c, 0.02)

    def test_canonical_key(self):
        wires = [('a', 'metal1', 10, 20), ('b', 'metal2', 25, 30)]
        tiles = [('fill', 'metal1', 35, 40)]
        shift = lambda items: [(name, layer, left + 100, right + 100) for name, layer, left, right in reversed(items)]
        self.assertEqual(pex._geometry_key(wires, tiles), pex._geometry_key(shift(wires), shift(tiles)))
        self.assertNotEqual(pex._geometry_key(wires, tiles), pex._geometry_key(wires, []))

    def test_section_reuse_and_rc_corners(self):
        self.assertEqual(self.model['length_nm'], 100_000)
        self.assertEqual(self.model['unique_solves'], 8)
        # 8 route sections + 8 equivalence + 2 bridge + 3 refinement solves.
        self.assertEqual(self.solves, 21)
        self.assertEqual(set(self.model['layers']), set(pex.LAYERS))
        for layer, model in self.model['layers'].items():
            self.assertGreaterEqual(model['floating_tiles'], 20)
            self.assertGreater(model['mesh_cells'], model['dielectric_cells']['populated'])
            self.assertEqual(model['pitch_nm'], model['tile_length_nm'] + model['min_clearance_nm'])
            self.assertEqual(model['populated_length_nm'], model['populated_bays'] * model['tile_length_nm'])
            self.assertEqual(set(model['corners']), set(pex.CORNERS))
            previous = 0.
            for corner in pex.CORNERS:
                with self.subTest(layer=layer, corner=corner):
                    data = model['corners'][corner]
                    before, after = data['pre_fill'], data['post_fill']
                    self.assertEqual(before['R_ohm'], after['R_ohm'])
                    self.assertGreater(after['R_ohm'], previous)
                    previous = after['R_ohm']
                    matrix = np.array(after['maxwell_fF'])
                    self.assertLess(float(np.max(np.abs(matrix.sum(axis=0)))) / np.max(np.abs(matrix)), 1e-12)
                    self.assertGreater(after['C_coup_fF'], 0)
                    self.assertAlmostEqual(after['C_coup_fF'], -matrix[0, 2])
                    for name, values in after['conductors'].items():
                        self.assertGreater(values['C_total_fF'], before['conductors'][name]['C_total_fF'])
                        self.assertGreater(values['C_gnd_fF'], 0)
                        self.assertGreater(values['tau_ps'], before['conductors'][name]['tau_ps'])
                        self.assertGreater(values['fill_delta_pct'], 0)
            typ = model['corners']['typ']['post_fill']
            expected_R = pex.rules.wire_resistance(pex.rules.build_rule_table(pex.rules.load_stack()),
                                                   layer, 100_000, model['width_nm'])
            self.assertAlmostEqual(typ['R_ohm'], expected_R, places=8)

    def test_pi_ladder_matches_integrated_rc(self):
        lines = self.extraction.spice.decode('ascii').splitlines()
        starts = [i for i, line in enumerate(lines) if line.startswith('.subckt ')]
        self.assertEqual(len(starts), 12)
        for start in starts:
            _, name, *pins = lines[start].split()
            self.assertEqual(pins, ['aggressor_in', 'signal_in', 'victim_in', 'aggressor_out',
                                    'signal_out', 'victim_out', 'substrate'])
            *_, metal, corner = name.split('_')
            position, shunt = {'victim_in': 0.}, {'victim_in': 0.}
            coupling = ground = 0.
            for line in lines[start + 1:]:
                if line.startswith('.ends '):
                    self.assertEqual(line, f'.ends {name}')
                    break
                element, a, b, raw = line.split()
                value = float(raw)
                self.assertGreater(value, 0)
                if element.startswith('R') and a.startswith('victim_'):
                    position[b] = position[a] + value
                if element.startswith('C'):
                    for node in (a, b):
                        if node.startswith('victim_'):
                            shunt[node] = shunt.get(node, 0.) + value
                    if a.startswith('victim_') and b == 'substrate':
                        ground += value
                    if a.startswith('aggressor_') and b.startswith('victim_'):
                        coupling += value
            expected = self.model['layers']['metal' + metal[1:]]['corners'][corner]['post_fill']
            victim = expected['conductors']['victim']
            self.assertAlmostEqual(position['victim_out'], expected['R_ohm'], places=8)
            self.assertAlmostEqual(sum(shunt.values()) * 1e15, victim['C_total_fF'], places=9)
            self.assertAlmostEqual(ground * 1e15, victim['C_gnd_fF'], places=9)
            self.assertAlmostEqual(coupling * 1e15, expected['C_coup_fF'], places=9)
            self.assertAlmostEqual(sum(position[node] * cap for node, cap in shunt.items()) * 1e12,
                                   victim['tau_ps'], places=9)

    def test_all_planted_controls(self):
        for name in ('grounded_fill_mismodel', 'dropped_fill_tile', 'dielectric_permittivity_tamper'):
            self.assertEqual(self.controls[name]['status'], 1)
            self.assertGreaterEqual(self.controls[name]['relative_error'], 1e-12)
        self.assertEqual(self.controls['shorted_fill_to_signal'], {'status': 2})
        self.assertGreater(self.controls['grounded_fill_mismodel']['excess_ground_F_per_m'], 0)
        self.assertGreater(self.controls['dropped_fill_tile']['postfill_deficit_fF_typ'], 0)
        with TemporaryDirectory() as work:
            hardening = pex._hardening_probes(Path(work), self.record)
            self.assertEqual(hardening['status'], 0)
            self.assertEqual({name for name, status in hardening.items() if status == 2}, set(pex.REFUSAL_PROBES))
            self.assertEqual(len(pex.REFUSAL_PROBES), 15)
            self.assertEqual(hardening['upg_0775_umask_0002'], 0)
            self.assertEqual(hardening['hashseed_1_42'], 0)
            self.assertEqual(hardening['seed_receipt_sha256'], pex._digest(pex.receipt_io.canonical(self.record)))

    def test_receipt_cli_partial_and_tamper_codes(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        out = work / 'receipt'
        receipt = out / pex.RECEIPT
        verify = ['verify', '--receipt', str(out)]
        capture = ['capture', '--out', str(out)]
        timings = dict.fromkeys(self.extraction.runtime_ns['sections'], 1)
        extraction = replace(self.extraction, runtime_ns={'sections': timings, 'extraction': len(timings)})
        with patch.object(pex, '_receipt', side_effect=lambda: (
                extraction, self.environments, deepcopy(self.record))), redirect_stderr(io.StringIO()):
            self.assertEqual(pex.main(capture), 0)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o700)
            for file in out.iterdir():
                self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            original = receipt.read_bytes()
            self.assertEqual(pex.main(capture), 2)
            self.assertEqual(receipt.read_bytes(), original)
            self.assertEqual(pex.main(verify), 2)
            verify += ['--allow-partial']
            self.assertEqual(pex.main(verify), 0)
            bad = deepcopy(self.record)
            bad['extraction']['layers']['metal1']['mesh_cells'] = True
            receipt.write_bytes(pex.receipt_io.canonical(bad))
            self.assertEqual(pex.main(verify), 2)
            receipt.write_bytes(pex.receipt_io.canonical({**self.record, 'ordering': 'NATURAL'}))
            self.assertEqual(pex.main(verify), 1)
            receipt.write_bytes(original)
            with (out / pex.SPICE).open('ab') as stream:
                stream.write(b'* altered\n')
            self.assertEqual(pex.main(verify), 1)
            receipt.unlink()
            dest = work / 'receipt.json'
            dest.write_bytes(original)
            receipt.symlink_to(dest)
            self.assertEqual(pex.main(verify), 2)

    def test_strict_json(self):
        for raw in (b'{"schema":true}\n', b'{"schema":1,"schema":1}\n', b'{"schema":1,"a":NaN}\n',
                    b'{"schema":1,"a":Infinity}\n', b'{"schema":1,"a":1e999}\n', b'\xff', b'{"schema":1}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                pex._decode_receipt(raw)
        self.assertEqual(pex._decode_receipt(b'{"schema":1}\n'), {'schema': 1})
