# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the mismatch estimator, sentinel verifier and receipt publication."""

from contextlib import redirect_stderr
from dataclasses import replace
from io import StringIO
from pathlib import Path
import stat
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

import numpy as np

from tools import stage0_p5_rff_failopen as p5


class MismatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.analog = p5.analog_view()
        cls.extended = p5.extended_view(cls.analog)

    def test_exact_analog_invariance_in_shuffled_35000_cell_view(self):
        self.assertEqual(len(self.analog), 10_000)
        self.assertEqual(len(self.extended), 35_000)
        self.assertNotEqual(
            [cell for cell in self.extended if cell.device_uuid.int <= 10_000],
            self.analog,
        )
        base = dict(p5.bench_cards(self.analog, p5.mc_draws(self.analog, 381)))
        expanded = dict(p5.bench_cards(self.extended, p5.mc_draws(self.extended, 381)))
        self.assertEqual(sum(card.startswith("X") for card in expanded.values()), 25_000)
        self.assertEqual(p5.view_invariance(base, expanded), 0)

    def test_sequential_rng_breaks_the_same_view_comparison(self):
        def sequential(seed, devices):
            return np.random.default_rng(seed).standard_normal((len(devices), 2))

        base = dict(p5.bench_cards(self.analog, p5.mc_draws(self.analog, 381, local=sequential)))
        extended = dict(p5.bench_cards(self.extended, p5.mc_draws(self.extended, 381, local=sequential)))
        self.assertGreater(p5.view_invariance(base, extended), 0)

    def test_view_comparison_counts_binary64_bits(self):
        key = self.analog[0].device_uuid
        base = dict(p5.bench_cards(self.analog[:1], [(0., 1.)]))
        changed = dict(p5.bench_cards(self.analog[:1], [(-0., 1.)]))
        self.assertIn("delvto=-0", changed[key])
        self.assertEqual(p5.view_invariance(base, changed), 1)

    def test_invalid_rff_inputs_raise(self):
        device = self.analog[0]
        for features in (0, -1):
            with self.subTest(features=features), self.assertRaisesRegex(ValueError, "positive"):
                p5.mc_draws([device], 1, features)
        for coordinate in (float("nan"), float("inf"), -float("inf")):
            for axis in ("x", "y"):
                with self.subTest(coordinate=coordinate, axis=axis), self.assertRaisesRegex(ValueError, "finite"):
                    p5.mc_draws([replace(device, **{axis: coordinate})], 1)
        with self.assertRaisesRegex(ValueError, "duplicate device_uuid"):
            p5.mc_draws([device, replace(device, copy_k=1)], 1)

    def test_local_draw_is_keyed_by_all_four_tuple_fields(self):
        device = self.analog[0]
        baseline = next(p5.local_normals(42, [device]))
        self.assertEqual(next(p5.local_normals(42, [replace(device, x=123)])), baseline)
        self.assertNotEqual(next(p5.local_normals(43, [device])), baseline)
        for changes in ({"design_uuid": UUID(int=1)}, {"device_uuid": UUID(int=99)}, {"copy_k": 1}):
            self.assertNotEqual(next(p5.local_normals(42, [replace(device, **changes)])), baseline)

    def test_rff_field_varies_with_position_independently_of_local_draws(self):
        def zero_local(seed, devices):
            return [(0., 0.)] * len(devices)

        a, b, c = self.analog[:3]
        devices = [a, replace(b, x=a.x, y=a.y), replace(c, x=1000, y=1000)]
        draws = p5.mc_draws(devices, 8, local=zero_local)
        np.testing.assert_array_equal(draws[0], draws[1])
        self.assertNotEqual(draws[0, 0], draws[2, 0])
        self.assertNotEqual(draws[0, 1], draws[2, 1])


class SentinelTests(unittest.TestCase):
    def setUp(self):
        self.config = p5.Configuration(5)
        self.core = p5.load_core(self.config.corner)
        self.points = p5.sweep_points(0x134ABC)
        self.references = [(-25e-6, 19e-6, -current) for current in (24e-6, 23e-6, 22e-6)]
        self.rows = [
            dict(zip(p5.SAMPLE,
                     (point.tag, *ref, -25e-6, -100e-6, 1., 27., 90e-9, 50e-9,
                      self.points[0].tag, 1., 1.), strict=True))
            for point, ref in zip(self.points, self.references, strict=True)
        ]

    def run_result(self, rows, *, stderr="", model_flag="diomod=1 "):
        listing = (
            f"10 : .model nfet_core.1 nmos ( {model_flag})\n"
            f"20 : .model pfet_core.1 pmos ( {model_flag})\n"
            "30 : xn dn gn 0 0 probe_n 0 1\n40 : xp dp gp supply supply probe_p 0 1\n"
        )
        samples = "".join(p5.SAMPLE_MARKER + "\n" + "".join(f"{name} = {row[name]:.17g}\n" for name in p5.SAMPLE)
                          for row in rows)
        return CompletedProcess(["ngspice"], 0, stdout=listing + samples, stderr=stderr)

    def verify(self, rows, *, check_canary=True, **kwargs):
        return p5.verify_sentinel(self.run_result(rows, **kwargs), self.core, self.config,
                                  self.points, self.references, check_canary=check_canary)

    def assert_rejection(self, expected, rows, **kwargs):
        with self.assertRaises(p5.Rejection) as rejection:
            self.verify(rows, **kwargs)
        self.assertEqual(rejection.exception.code, expected)

    def test_clean_run_and_canary_ablation(self):
        self.assertEqual(self.verify(self.rows), self.rows)
        for row in self.rows:
            row["i(vc)"] = -25e-6
        self.assert_rejection("poison_canary", self.rows)
        self.assertEqual(self.verify(self.rows, check_canary=False), self.rows)

    def test_sweep_order_count_and_nonce(self):
        for rows in ([self.rows[1], self.rows[0], self.rows[2]], self.rows[:-1],
                     self.rows + [self.rows[-1]], [dict(self.rows[0], **{"v(tag)": 5}), *self.rows[1:]]):
            self.assert_rejection("sweep_echo", rows)
        run = self.run_result(self.rows)
        run.stdout += "v(tag) = 1234\n"
        with self.assertRaises(p5.Rejection) as rejection:
            p5.verify_sentinel(run, self.core, self.config, self.points, self.references)
        self.assertEqual(rejection.exception.code, "sweep_echo")

    def test_each_electrical_check_is_load_bearing(self):
        injections = (
            ("effective_configuration", "i(vn)", -25e-6 * (1 + 1.1e-6)),
            ("effective_configuration", "i(vp)", 19e-6 * (1 + 1.1e-6)),
            ("multiplier", "i(vfour)", -25e-6 * (4 + 1.1e-6)),
            ("operating_range", "v(supply)", 1.11),
            ("operating_range", "v(temperature)", 126.),
            ("geometry", "@mone[w]", 89e-9),
            ("geometry", "@mone[l]", 49e-9),
            ("parameter_include", "v(param_echo)", 0.),
            ("model_declaration", "@nfet_core.1[diomod]", 0.),
            ("readback", "i(vn)", float("nan")),
        )
        for expected, column, value in injections:
            with self.subTest(column=column, expected=expected):
                rows = [dict(self.rows[0], **{column: value}), *self.rows[1:]]
                self.assert_rejection(expected, rows)
        self.assert_rejection("model_declaration", self.rows, model_flag="")

    def test_warnings_override_successful_exit_and_complete_readbacks(self):
        self.assert_rejection("duplicate_subcircuit", self.rows, stderr="Warning: redefinition of .subckt x, ignored\n")
        self.assert_rejection("convergence", self.rows, stderr="Warning: Dynamic gmin stepping failed\n")

    def test_generated_decks_use_hoisted_cards_and_independent_tags(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            draws = p5.monitor_draws(self.config)
            deck = p5.sentinel_deck(work, self.core, self.config, self.points, draws)
            library = (work / "trusted/zpdk45.lib").read_text()
            self.assertEqual(library.count("\n.model "), 2)
            self.assertNotIn(".if", deck + library)
            self.assertNotIn("agauss(", deck + library)
            for point in self.points:
                self.assertIn(f"alterparam marker={point.canary_shift:.17g}\nreset\nalter Vtag {point.tag}\nop", deck)


class ReceiptTests(unittest.TestCase):
    def test_canonical_private_receipt_and_failed_replacement(self):
        with TemporaryDirectory() as directory:
            out = Path(directory) / "p5.json"
            out.write_text("previous")
            out.chmod(0o644)
            p5.write_receipt(out, {"z": 1, "a": 2})
            previous = b'{"a":2,"z":1}\n'
            self.assertEqual(out.read_bytes(), previous)
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            with self.assertRaises(ValueError):
                p5.write_receipt(out, {"bad": float("nan")})
            with patch.object(p5.os, "replace", side_effect=OSError("interrupted")), self.assertRaises(OSError):
                p5.write_receipt(out, {"new": 1})
            self.assertEqual(out.read_bytes(), previous)
            self.assertEqual(list(out.parent.iterdir()), [out])

    def test_cli_refuses_unsafe_parents_before_launching_ngspice(self):
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            target = parent / "target"
            target.mkdir()
            symlink = parent / "link"
            symlink.symlink_to(target, target_is_directory=True)
            world = parent / "world"
            world.mkdir()
            world.chmod(0o777)
            for unsafe in (symlink, world):
                with self.subTest(unsafe=unsafe.name), patch.object(p5, "ngspice_version") as version:
                    with redirect_stderr(StringIO()):
                        self.assertEqual(p5.main(["bench10k", "--out", str(unsafe / "p5.json")]), 2)
                    version.assert_not_called()
            self.assertFalse(any(target.iterdir()))
            self.assertFalse(any(world.iterdir()))

    def test_simulator_environment_is_single_threaded(self):
        with TemporaryDirectory() as directory, patch.object(p5.subprocess, "run") as run:
            p5.simulate("ngspice", Path(directory), "test\n.end\n")
            env = run.call_args.kwargs["env"]
            for name in ("OMP_THREAD_LIMIT", "OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
                self.assertEqual(env[name], "1")
