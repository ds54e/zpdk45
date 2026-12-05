# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Unit controls and native replay for the predictive Monte Carlo harness."""

import sys
sys.dont_write_bytecode = True

from env.python_requirement import require_python
require_python()

from hashlib import sha256
import json
import math
import os
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory
import unittest

from tools import v30_mc_yield_sensitivity as mc


def write_process_spec(path, **overrides):
    spec = dict(schema_version=1, provenance="project value", description="Synthetic integration fixture",
                basis="Exercise the overlay independently of its nominal local draws",
                sigma_vth_v=0.005, sigma_beta_rel=0.02)
    spec.update(overrides)
    raw = json.dumps(spec).encode("utf-8")
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


class MonteCarloTests(unittest.TestCase):
    def test_seed_hash_and_range(self):
        raw = b'[20261203,"diff_pair:100",0]'
        expected = 1 + int(sha256(raw).hexdigest(), 16) % (2**31 - 1)
        self.assertEqual(mc.derive_trial_seed(20261203, "diff_pair:100", 0), expected)
        draws = {mc.derive_trial_seed(20261203, f"bench-{stream}", index)
                 for stream in range(10) for index in range(100)}
        self.assertEqual(len(draws), 1000)
        self.assertTrue(all(1 <= seed <= 2**31 - 1 for seed in draws))

    def test_seed_independent_of_python_hash(self):
        code = ("from tools.v30_mc_yield_sensitivity import derive_trial_seed; "
                "print([derive_trial_seed(47, 'trial', i) for i in range(8)])")
        outputs = [subprocess.run([sys.executable, "-B", "-c", code], cwd=mc.ROOT,
                                  env={**os.environ, "PYTHONHASHSEED": seed}, timeout=10,
                                  check=True, capture_output=True, text=True).stdout for seed in ("1", "42")]
        self.assertEqual(*outputs)
        self.assertEqual(json.loads(outputs[0]), [mc.derive_trial_seed(47, "trial", i) for i in range(8)])

    def test_inverter_seeds_paired_across_corners_and_independent_of_other_benches(self):
        trial_count = 25
        plan = mc.trial_plan(mc.MASTER_SEED, trial_count)
        typical_seeds = plan["inverter", "tt_mc"][3]
        self.assertEqual(len(typical_seeds), trial_count)
        for corner in ("ss_mc", "ff_mc"):
            self.assertEqual(plan["inverter", corner][3], typical_seeds)
        for width in mc.WIDTHS_NM:
            self.assertEqual(len(plan["diff_pair", width][3]), trial_count)
        independent_seeds = [*typical_seeds, *(seed for group, trial in plan.items() if group[0] != "inverter"
                                              for seed in trial[3])]
        self.assertEqual(len(set(independent_seeds)), len(independent_seeds))

    def test_wilson_95(self):
        for k, expected in ((0, (0.0, 0.2775327998628892)),
                            (5, (0.236593090512564, 0.763406909487436)),
                            (10, (0.7224672001371107, 1.0))):
            with self.subTest(k=k):
                for actual, bound in zip(mc.wilson_95(k, 10), expected, strict=True):
                    self.assertAlmostEqual(actual, bound, places=14)
        for k, n in ((0, 0), (-1, 10), (11, 10), (True, 1)):
            with self.subTest(k=k, n=n), self.assertRaises(ValueError):
                mc.wilson_95(k, n)

    def test_pelgrom_checks_spread_ratio_and_bias(self):
        id_over_gm = dict.fromkeys(mc.WIDTHS_NM, 0.05)
        good = {width: dict(n=24, std=std, mean=0) for width, std in zip(mc.WIDTHS_NM, (0.060, 0.030, 0.015))}
        self.assertEqual(mc.verify_pelgrom(good, id_over_gm)["measured_ratio"], 4)
        for width, changes, reason in (
            (400, {"std": 0.08}, "non_monotonic_pelgrom_spread"),
            (1600, {"std": 0}, "zero_mismatch_spread"),
            (1600, {"std": 0.008}, "pelgrom_spread_ratio"),
            (400, {"std": 0.05}, "pelgrom_analytical_spread_400nm"),
            (100, {"mean": 0.06}, "biased_offset_100nm"),
            (400, {"n": 23}, "insufficient_pelgrom_trials"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                mc.verify_pelgrom({**good, width: {**good[width], **changes}}, id_over_gm)

    def test_inverter_rejects_nonpositive_span_for_each_metric(self):
        metrics = ("delay_rise_s", "delay_fall_s", "transition_rise_s", "transition_fall_s")
        typical = [dict.fromkeys(metrics, value) for value in (30e-12, 31e-12)]
        fast = [dict.fromkeys(metrics, value) for value in (27e-12, 28e-12)]
        for metric in metrics:
            for span in (0, -1e-12):
                slow = [{**row, metric: paired[metric] + span} for row, paired in zip(typical, fast, strict=True)]
                with self.subTest(metric=metric, span=span), self.assertRaisesRegex(
                    ValueError, f"inverter_slow_mean_not_above_fast_{metric}"
                ):
                    mc.inverter_report({"tt_mc": typical, "ss_mc": slow, "ff_mc": fast})

    def test_driver_seeds_before_sourcing(self):
        deck = mc.driver_deck(12, "op", ("v(out)",))
        self.assertIn("setseed 12\nsource payload.cir\n", deck)
        for commands in (["source payload.cir", "setseed 12"], ["source payload.cir"],
                         ["setseed 12", "source payload.cir", "source payload.cir"]):
            with self.subTest(commands=commands), self.assertRaisesRegex(ValueError, "setseed_must_precede_source"):
                mc.validate_seed_order(commands)
        for seed in (0, 2**31, True):
            with self.subTest(seed=seed), self.assertRaisesRegex(ValueError, "seed out of range"):
                mc.driver_deck(seed, "op", ("v(out)",))

    def test_fail_closed_on_diagnostics_at_zero_exit(self):
        for diagnostic in ("Warning: redefinition of .subckt abc, ignored", "could not find a valid modelname",
                           "Warning: singular matrix", "DC solution failed to converge", "simulation(s) aborted"):
            for stdout, stderr in ((diagnostic, ""), ("", diagnostic)):
                with self.subTest(stdout=stdout, stderr=stderr), self.assertRaisesRegex(RuntimeError, "ngspice failed"):
                    mc.check_spice_result(subprocess.CompletedProcess([], 0, stdout, stderr))
        with self.assertRaisesRegex(RuntimeError, "exit 1"):
            mc.check_spice_result(subprocess.CompletedProcess([], 1, "", ""))

    def test_process_spec_needs_an_exact_pin_and_project_provenance(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "process.json"
            digest = write_process_spec(path)
            pin = mc.load_process_spec(path, digest.upper())
            self.assertEqual(pin["sha256"], digest)
            self.assertEqual(pin["spec"]["provenance"], "project value")
            with self.assertRaisesRegex(ValueError, "explicit SHA-256"):
                mc.load_process_spec(path, None)
            path.write_bytes(path.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                mc.load_process_spec(path, digest)
            with self.assertRaisesRegex(ValueError, "must be supplied together"):
                mc.run_experiment(process_spec=path)
            for key, value in (("schema_version", True), ("description", ""), ("basis", " ")):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                    mc.load_process_spec(path, write_process_spec(path, **{key: value}))
            raw = b'{"schema_version": 1, "schema_version": 1}'
            path.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "duplicate process-spec key"):
                mc.load_process_spec(path, sha256(raw).hexdigest())
        rejections = mc.invalid_process_control()
        self.assertEqual(len(rejections), 10)
        self.assertIn("provenance", rejections["missing_provenance"])

    def test_process_draw_is_repeatable_and_zero_sigmas_disable_it(self):
        spec = {"sigma_vth_v": 0.01, "sigma_beta_rel": 0.04}
        draw = mc.process_draw(123, 4, spec)
        self.assertEqual(draw, mc.process_draw(123, 4, spec))
        self.assertNotEqual(draw, mc.process_draw(123, 5, spec))
        self.assertGreater(draw.mobility_factor, 0)
        zero = mc.process_draw(123, 4, dict.fromkeys(spec, 0))
        self.assertEqual(zero, mc.ProcessDraw(0, 1))
        self.assertEqual(mc.overlay_commands([("xdut", False)], zero), ())

    def test_receipt_permissions_and_failed_write_preserve_previous_bytes(self):
        with TemporaryDirectory() as directory:
            out = Path(directory)
            path = mc.write_receipt(out, {"value": 1})
            self.assertEqual(path.name, mc.RECEIPT_NAME)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            previous = path.read_bytes()
            with self.assertRaises(ValueError):
                mc.write_receipt(out, {"value": math.nan})
            self.assertEqual(path.read_bytes(), previous)
            self.assertEqual(list(out.iterdir()), [path])


@unittest.skipIf(os.environ.get("ZPDK45_TEST_MODE") == "fast", "requires pinned ngspice 44.2")
class LiveMonteCarloTests(unittest.TestCase):
    def run_cli(self, work, *options):
        result = subprocess.run(
            [sys.executable, "-B", str(mc.ROOT / "tools/v30_mc_yield_sensitivity.py"),
             "--out", str(work), "--jobs", "2", *options],
            cwd=work, env={**os.environ, "OMP_THREAD_LIMIT": "1"}, timeout=600, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return work / mc.RECEIPT_NAME

    def test_live_circuit_campaign_with_pinned_overlay_and_replay(self):
        with TemporaryDirectory() as directory:
            work = Path(directory)
            process_spec = work / "process.json"
            digest = write_process_spec(process_spec)
            path = self.run_cli(work, "--process-spec", str(process_spec), "--process-spec-sha256", digest)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            self.assertEqual(set(work.iterdir()), {path, process_spec})
            receipt = json.loads(path.read_bytes())

        self.assertEqual(receipt["ngspice_version"], "44.2")
        self.assertEqual(receipt["mc_library_sha256"], sha256(mc.MC_LIBRARY.read_bytes()).hexdigest())
        self.assertEqual(receipt["master_seed"], 20261203)
        pair = receipt["diff_pair"]
        spreads = [pair["by_width_nm"][str(width)]["std"] for width in mc.WIDTHS_NM]
        self.assertGreater(spreads[0], spreads[1])
        self.assertGreater(spreads[1], spreads[2])
        self.assertGreater(spreads[2], 0)
        self.assertTrue(2.4 <= pair["measured_ratio"] <= 6.5)
        for width, metric in pair["by_width_nm"].items():
            with self.subTest(width=width):
                self.assertEqual(metric["n"], mc.DEFAULT_DIFF_PAIR_TRIALS)
                self.assertLessEqual(abs(metric["mean"]), 4 * metric["std"] / math.sqrt(metric["n"]))
                root_area_um = math.sqrt(int(width) * 50) / 1000
                dvt_mv = 3.2 / root_area_um
                id_over_gm_v = metric["id_over_gm_v"]
                self.assertGreater(id_over_gm_v, 0)
                self.assertEqual(metric["v_ov_nom_v"], 2 * id_over_gm_v)
                beta_offset_mv = 1000 * id_over_gm_v * (0.056 / root_area_um)
                vos_mv = math.sqrt(dvt_mv**2 + beta_offset_mv**2)
                self.assertAlmostEqual(metric["sigma_dvt_expected_mv"], dvt_mv)
                self.assertAlmostEqual(metric["sigma_vos_expected_mv"], vos_mv)
                self.assertAlmostEqual(metric["analytical_std_v"], vos_mv / 1000)
                ratio = metric["std"] * 1000 / vos_mv
                self.assertAlmostEqual(metric["measured_to_expected_sigma_ratio"], ratio)
                self.assertTrue(0.6 <= ratio <= 1.4)

        inv = receipt["inverter"]
        for corner in mc.INV_CORNERS:
            self.assertEqual(inv["corners"][corner]["joint_yield"]["n"], 24)
        expected_span_ps = {"delay_rise_s": 6.1, "delay_fall_s": 4.1,
                            "transition_rise_s": 5.5, "transition_fall_s": 1.4}
        for metric, expected_ps in expected_span_ps.items():
            typical = inv["corners"]["tt_mc"]["metrics"][metric]
            slow = inv["corners"]["ss_mc"]["metrics"][metric]["mean"]
            fast = inv["corners"]["ff_mc"]["metrics"][metric]["mean"]
            self.assertGreater(slow, fast)
            span = inv["global_corner_span_s"][metric]
            self.assertEqual(span, slow - fast)
            self.assertAlmostEqual(span * 1e12, expected_ps, delta=0.5, msg=metric)
            self.assertGreater(inv["local_mismatch_3sigma_s"][metric], 0)
            self.assertEqual(inv["local_mismatch_3sigma_s"][metric], 3 * typical["std"])

        ram = receipt["sram"]
        self.assertIn(ram["worst_snm_skew_corner"], ("fs_mc", "sf_mc"))
        self.assertLess(ram["corners"]["tt_mc"]["metrics"]["snm_min_v"]["mean"], ram["nominal_tt"]["snm_min_v"])
        for corner, summary in ram["corners"].items():
            metrics = summary["metrics"]
            self.assertGreater(metrics["snm_min_v"]["std"], 0)
            self.assertGreater(metrics["i_read_a"]["std"], 0)
            self.assertLessEqual(metrics["snm_min_v"]["mean"], metrics["snm_left_v"]["mean"])
            self.assertLessEqual(metrics["snm_min_v"]["mean"], metrics["snm_right_v"]["mean"])
            for name in ("snm_yield", "i_read_yield", "joint_yield"):
                outcome = summary[name]
                self.assertEqual(outcome["n"], 24 if corner == "tt_mc" else 10)
                self.assertEqual(outcome["wilson_95"], list(mc.wilson_95(outcome["passed"], outcome["n"])))

        controls = receipt["negative_controls"]
        self.assertEqual(set(controls), {"deterministic_tt_zero_spread", "repeated_seed_collapse",
                                         "setseed_after_source_guard", "invalid_process_spec"})
        self.assertTrue(all(control["status"] == "refused" for control in controls.values()))
        self.assertEqual(controls["deterministic_tt_zero_spread"]["std_v"], 0)
        self.assertEqual(controls["deterministic_tt_zero_spread"]["reason"], "zero_mismatch_spread")
        self.assertEqual(controls["repeated_seed_collapse"]["reason"], "identical_trial_draws")
        self.assertEqual(controls["repeated_seed_collapse"]["replay_delta_v"], 0)
        self.assertNotEqual(controls["repeated_seed_collapse"]["changed_seed_delta_v"], 0)
        self.assertEqual(controls["setseed_after_source_guard"]["reason"], "setseed_must_precede_source")
        self.assertEqual(len(controls["invalid_process_spec"]["cases"]), 10)

        overlay = receipt["process_overlay"]
        self.assertEqual(overlay["sha256"], digest)
        groups = overlay["typical_corner"]
        overlay_metrics = [
            ("diff_pair", str(width), "offset_v", mc.DEFAULT_DIFF_PAIR_TRIALS) for width in mc.WIDTHS_NM
        ] + [("inverter", "tt_mc", "delay_rise_s", 24), ("sram", "tt_mc", "snm_min_v", 24)]
        for bench, group, metric, samples in overlay_metrics:
            with self.subTest(bench=bench, group=group):
                stats = groups[bench][group]["paired_delta"][metric]
                self.assertEqual(stats["n"], samples)
                self.assertGreater(stats["std"], 0)

    def test_live_diff_pair_passes_with_master_seed_one(self):
        with TemporaryDirectory() as directory:
            path = self.run_cli(Path(directory), "--master-seed", "1")
            receipt = json.loads(path.read_bytes())
        self.assertEqual(receipt["master_seed"], 1)
        for width in mc.WIDTHS_NM:
            with self.subTest(width=width):
                stats = receipt["diff_pair"]["by_width_nm"][str(width)]
                self.assertEqual(stats["n"], mc.DEFAULT_DIFF_PAIR_TRIALS)
                self.assertTrue(0.6 <= stats["measured_to_expected_sigma_ratio"] <= 1.4)

    def test_live_threshold_overlay_shifts_both_inverter_edges(self):
        spice = mc.executable("ngspice")
        seed = mc.trial_plan(mc.MASTER_SEED, 24)["inverter", "tt_mc"][3][0]
        baseline = mc.inverter(spice, "tt_mc", seed)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "process.json"
            # Hold mobility constant so only the nMOS and pMOS thresholds move.
            digest = write_process_spec(path, sigma_beta_rel=0)
            pinned = mc.load_process_spec(path, digest)
            for index, direction in ((6, -1), (7, 1)):
                draw = mc.process_draw(mc.MASTER_SEED, index, pinned["spec"])
                self.assertGreater(direction * draw.vth_v, 0)
                shifted = mc.inverter(spice, "tt_mc", seed, draw)
                for metric in ("delay_rise_s", "delay_fall_s"):
                    with self.subTest(index=index, metric=metric):
                        # A few mV of threshold shift moves these delays by a fraction of a ps.
                        signed_delta_ps = direction * (shifted[metric] - baseline[metric]) * 1e12
                        self.assertGreater(signed_delta_ps, 0.1)
                        self.assertLess(signed_delta_ps, 2.0)

            digest = write_process_spec(path, sigma_vth_v=0, sigma_beta_rel=0)
            pinned = mc.load_process_spec(path, digest)
            zero = mc.process_draw(mc.MASTER_SEED, 0, pinned["spec"])
            unshifted = mc.inverter(spice, "tt_mc", seed, zero)
            for metric, value in baseline.items():
                with self.subTest(metric=metric):
                    self.assertAlmostEqual(unshifted[metric], value, delta=1e-15)

    def test_live_mobility_overlay_shifts_both_inverter_edges(self):
        spice = mc.executable("ngspice")
        # This local draw leaves both propagation delays sensitive to mobility.
        seed = mc.trial_plan(mc.MASTER_SEED, mc.DEFAULT_TRIALS)["inverter", "tt_mc"][3][1]
        baseline = mc.inverter(spice, "tt_mc", seed)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "process.json"
            digest = write_process_spec(path, sigma_vth_v=0, sigma_beta_rel=0.05)
            pinned = mc.load_process_spec(path, digest)
            for index, direction in ((0, 1), (8, -1)):
                draw = mc.process_draw(mc.MASTER_SEED, index, pinned["spec"])
                self.assertEqual(draw.vth_v, 0)
                self.assertGreater(direction * (draw.mobility_factor - 1), 0)
                shifted = mc.inverter(spice, "tt_mc", seed, draw)
                for metric in ("delay_rise_s", "delay_fall_s"):
                    with self.subTest(index=index, metric=metric):
                        # Higher mobility speeds up both edges at fixed threshold.
                        signed_delta_ps = direction * (baseline[metric] - shifted[metric]) * 1e12
                        self.assertGreater(signed_delta_ps, 0.1)

    def test_native_model_errors_refused_even_when_driver_quits(self):
        spice = mc.executable("ngspice")
        circuit = ["Vin in 0 0", "Rin in 0 1k"]
        for invalid, diagnostic in (
            (f'.lib "{mc.MC_LIBRARY}" ss_mc', r"Warning: redefinition of \.subckt"),
            ("Mbad in in 0 0 unknown_probe_model w=100n l=50n", "could not find a valid modelname"),
        ):
            with self.subTest(diagnostic=diagnostic), self.assertRaisesRegex(RuntimeError, diagnostic):
                mc.simulate(spice, "tt_mc", 23, [*circuit, invalid], "dc Vin 0 1 .1",
                            ("i(vin)",), "v-sweep", 0, 1)
