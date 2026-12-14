# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the gate and ledger without invoking EDA tools."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.digital import harvest_replay
from checks.evidence_schema import validate_receipt
from checks.probes import harvest_provenance as ledger, hvt_lvf_gate as gate
from tools.strict_io import canonical_json

SHA, OTHER = "7" * 64, "9" * 64
POINT = (5., 2., "rise")
# One distinct digest per identity field, so replacing a value changes exactly that field everywhere.
IDENTITY = {name: char * 64 for name, char in zip(gate.DIGESTS[:-1], "abcde")}
def result(formula, seed):
    return f"{formula}{seed}".rjust(64, "f")

def fixture(cell="BUF_X8_HVT"):
    nominal = {(s, l, edge): 10. for s, l in gate.REPRESENTATIVE_POINTS for edge in ("rise", "fall")}
    identity = IDENTITY | dict(cell=cell, pvt_corner=gate.REPRESENTATIVE_CORNER, n_mc=128, producer_id="fixture",
                               eda_versions=dict(gate.EDA_VERSIONS))
    f1, f2 = [{seed: dict(identity, mc_formula_id=formula, rng_seed=seed, arc_index=0, dropped_samples=0,
                          result_sha256=result(index, seed),
                          points={p: dict(sigma_ps=sigma, sigma_zero_ps=0, delta_vth_ps=1, delta_u0_ps=1, nominal_ps=10)
                                  for p in nominal}) for seed in (4101, 4102)}
              for index, formula, sigma in zip((1, 2), ledger.FORMULAS, (1., 2.))]
    card = IDENTITY["expanded_model_sha256"], IDENTITY["hvt_cdl_sha256"]
    rows = [dict(zip(ledger.PROVENANCE_KEYS, ("fixture", *card, gate.CANDIDATE_FORMULA, gate.REPRESENTATIVE_CORNER,
                                             seed, 128)), result_sha256=result(1, seed)) for seed in f1]
    pocv = dict(cell=cell, arc_index=0, sigma_multiplier=3, unannotated_nets=0, ocv_sigma_nonzero_values=6,
                liberty_sha256=SHA, readback_sha256=SHA, result_sha256=result(1, 4101), arrival_zero_ps=0.,
                arrival_with_sigma_ps=.1,
                all_zero_sigma_table=dict(expected="FAIL", observed="FAIL", passed=True))
    return dict(evidence=f1[4101].copy(), f1_runs=f1, f2_runs=f2, v21_nominal_ps=nominal,
                bare_pelgrom_ok=True, pocv_report=pocv, provenance_records=rows)

def patched(*edits):
    """Return a clean fixture with each (path..., key, value) edit applied."""
    args = fixture()
    for *path, key, value in edits:
        node = args
        for part in path:
            node = node[part]
        node[key] = value
    return args

def swap(node, old, new):
    if isinstance(node, dict):
        return {key: swap(value, old, new) for key, value in node.items()}
    if isinstance(node, list):
        return [swap(value, old, new) for value in node]
    return new if node == old else node

def controls():
    """Yield (name, arguments, stages as b1 b2 b3 provenance, receipt verdict); P, F, U, I abbreviate verdicts."""
    runs = [(group, seed) for group in ("f1_runs", "f2_runs") for seed in (4101, 4102)]
    tools = dict(gate.EDA_VERSIONS, ngspice="0")
    yield "tool pins", patched(*((*run, "eda_versions", tools) for run in [("evidence",), *runs])), "FFPP", "FAIL"
    yield "cell allowlist", swap(fixture(), "BUF_X8_HVT", "NAND2_X1_HVT"), "FUFP", "UNSUPPORTED"
    yield "evidence binding", patched(("evidence", "producer_sha256", OTHER)), "FPPP", "FAIL"
    for run in (("f1_runs", 4102), ("f2_runs", 4101)):
        for field, value in (("variation_json_sha256", OTHER), ("sensitivity_json_sha256", OTHER),
                             ("producer_sha256", OTHER), ("eda_versions", tools)):
            yield f"{run} {field}", patched((*run, field, value)), "PFPP", "FAIL"
    for field, value in (("expanded_model_sha256", OTHER), ("hvt_cdl_sha256", OTHER), ("result_sha256", "g" * 64),
                         ("dropped_samples", 1), ("arc_index", 1)):
        yield field, patched(("f2_runs", 4101, field, value)), "PFPP", "FAIL"
    yield "pelgrom", patched(("bare_pelgrom_ok", False)), "PFPP", "FAIL"
    yield "mobility", patched(("f1_runs", 4102, "points", POINT, "delta_u0_ps", 0)), "PFPP", "FAIL"
    yield "copied F1 seed", patched(("f1_runs", 4102, "result_sha256", result(1, 4101)),
                                    ("provenance_records", 1, "result_sha256", result(1, 4101))), "PFPP", "FAIL"
    yield "copied F2 seed", patched(("f2_runs", 4102, "result_sha256", result(2, 4101).upper())), "PFPP", "FAIL"
    for field, value in (("cell", "INV_X1_HVT"), ("arc_index", 1), ("result_sha256", OTHER)):
        yield f"consumer {field}", patched(("pocv_report", field, value)), "PPFP", "FAIL"
    yield "no consumer report", patched(("pocv_report", None)), "PPIP", "INCONCLUSIVE"
    yield "provenance", patched(("provenance_records", 1, "result_sha256", OTHER)), "PPPF", "FAIL"

class GateTests(unittest.TestCase):
    def test_negative_controls(self):
        words = dict(P="PASS", F="FAIL", U="UNSUPPORTED", I="INCONCLUSIVE")
        for name, args, stages, verdict in controls():
            with self.subTest(name):
                receipt = gate.hvt_lvf_gate_receipt(**args)
                self.assertEqual((list(receipt["stages"].values()), receipt["verdict"]),
                                 ([words[code] for code in stages], verdict))

    def test_receipt_identity(self):
        clean = gate.hvt_lvf_gate_receipt(**fixture())
        digests = [*IDENTITY.values(), *(result(index, seed) for index in (1, 2) for seed in (4101, 4102)), SHA]
        self.assertEqual(len(set(digests)), len(digests))
        for old in digests:
            with self.subTest(old):
                changed = gate.hvt_lvf_gate_receipt(**swap(fixture(), old, OTHER))
                self.assertEqual(changed["verdict"], "PASS")
                self.assertNotEqual(canonical_json(changed), canonical_json(clean))
        self.assertNotIn("liberty_sha256", gate.hvt_lvf_gate_receipt(**patched(("pocv_report", None)))["identity"])

    def test_receipt(self):
        for cell in ("BUF_X8_HVT", "INV_X1_HVT"):
            receipt = validate_receipt(gate.hvt_lvf_gate_receipt(**fixture(cell)))
            self.assertEqual(list(receipt["stages"].values()), ["PASS"] * 4)
            self.assertEqual((receipt["verdict"], receipt["metrics"]["max_f1_f2_rel_diff"]), ("PASS", .5))
        self.assertEqual(gate.evaluate_b1_identity(fixture()["evidence"] | {"producer_sha256": "g" * 64}),
                         (False, ["producer_sha256"]))

    def test_f1_failures_keep_f2_as_control(self):
        for field, value in (("nominal_ps", 10.21), ("sigma_ps", 1.26), ("delta_vth_ps", 0), ("sigma_zero_ps", 2e-6)):
            with self.subTest(field=field):
                args = fixture()
                args["f1_runs"][4102]["points"][POINT][field] = value
                result = gate.hvt_lvf_gate_receipt(**args)
                self.assertEqual(result["verdict"], "FAIL")
                self.assertEqual(result["b2"]["formula_verdicts"], dict(zip(ledger.FORMULAS, ("FAIL", "PASS"))))

    def test_exact_decimal_limits(self):
        runs = [(group, seed) for group in ("f1_runs", "f2_runs") for seed in (4101, 4102)]
        for nominal, verdict in ((12.24, "PASS"), (12.25, "FAIL")):  # 2 % of 12 is 12.24
            args = patched(("v21_nominal_ps", POINT, 12), *((*run, "points", POINT, "nominal_ps", nominal) for run in runs))
            self.assertEqual(gate.hvt_lvf_gate_receipt(**args)["stages"]["b2"], verdict)
        for sigma, verdict in ((.09, "PASS"), (.089, "FAIL")):  # 20 % below .1125 is .09
            args = patched(*(("f1_runs", seed, "points", POINT, "sigma_ps", value)
                             for seed, value in ((4101, .1125), (4102, sigma))))
            self.assertEqual(gate.hvt_lvf_gate_receipt(**args)["stages"]["b2"], verdict)
        pocv = fixture()["pocv_report"]
        for varied, verdict in ((100.0001, "FAIL"), (100.00011, "PASS")):  # the rise must exceed 1e-4 ps
            self.assertEqual(gate.evaluate_b3_opensta(pocv | dict(arrival_zero_ps=100, arrival_with_sigma_ps=varied))["verdict"], verdict)
        mixed = pocv | dict(liberty_sha256="ab" * 32, readback_sha256="AB" * 32)
        self.assertEqual(gate.evaluate_b3_opensta(mixed)["verdict"], "PASS")

    def test_pocv_and_scope(self):
        args = fixture()
        for patch in (dict(ocv_sigma_nonzero_values=0), dict(arrival_with_sigma_ps=1e-4), dict(all_zero_sigma_table={}),
                      dict(readback_sha256="b" * 64), dict(unannotated_nets=1), dict(sigma_multiplier=2)):
            self.assertEqual(gate.evaluate_b3_opensta(args["pocv_report"] | patch)["verdict"], "FAIL")
        for edge in ("rise", "fall"):
            del args["f1_runs"][4102]["points"][5., 2., edge]
        self.assertEqual(gate.hvt_lvf_gate_receipt(**args)["verdict"], "UNSUPPORTED")
        args["evidence"]["pvt_corner"] = "ss_0p90V_125C"
        self.assertEqual(gate.hvt_lvf_gate_receipt(**args)["verdict"], "UNSUPPORTED")

    def test_ledger(self):
        row = fixture()["provenance_records"][0]
        for field, value in (("rng_seed", True), ("n_mc", True), ("mc_formula_id", "F3"), ("mc_formula_id", ""),
                             ("model_card_sha256", "g" * 64), ("cdl_sha256", "a" * 63)):
            with self.subTest(field=field, value=value):
                self.assertRaises(ValueError, ledger.extract_key, row | {field: value})
        corner = row | {"pvt_corner": "ss_0p90V_125C"}
        outside = ledger.build_provenance_ledger([corner])
        self.assertEqual((outside["verdict"], outside["ineligible"]), ("UNSUPPORTED", [corner]))
        self.assertEqual(ledger.build_provenance_ledger([row, row.copy()])["records"], [row])
        other = row | {"result_sha256": OTHER}
        result = ledger.build_provenance_ledger([row, other])
        self.assertEqual((result["verdict"], result["records"]), ("FAIL", []))
        self.assertCountEqual(result["conflicts"], [row, other])
        self.assertEqual(ledger.build_provenance_ledger([row, row | {"mc_formula_id": gate.REFERENCE_FORMULA}])["verdict"], "FAIL")

    def test_publication(self):
        receipt = gate.hvt_lvf_gate_receipt(**fixture())
        with TemporaryDirectory() as directory:
            out = Path(directory) / "receipt.json"
            out.parent.chmod(0o755)
            self.assertRaises(ValueError, gate.publish_receipt, out, receipt)
            out.parent.chmod(0o700)
            gate.publish_receipt(out, receipt)
            self.assertEqual(out.read_bytes(), canonical_json(receipt))
            self.assertRaises(FileExistsError, ledger.publish_ledger, out, {})
            (out.parent / "link").symlink_to(out)
            self.assertRaises(ValueError, ledger.publish_ledger, out.parent / "link", {})

    def test_receipt_is_signed_and_replays(self):
        receipt = gate.hvt_lvf_gate_receipt(**fixture())
        body = {key: value for key, value in receipt.items() if key != "sha256"}
        self.assertEqual((receipt["sha256"], receipt["metrics"]["waveform_bytes_retained"], receipt["pvt_corner"],
                          receipt["mc_formula_id"]),
                         (harvest_replay.body_digest(body), 0, gate.REPRESENTATIVE_CORNER, gate.CANDIDATE_FORMULA))
        unstated = gate.hvt_lvf_gate_receipt(**patched(("evidence", "pvt_corner", 1), ("evidence", "mc_formula_id", None)))
        self.assertFalse({"pvt_corner", "mc_formula_id"} & unstated.keys())
        for key, value, verdict in (*(("evidence", v, "UNSUPPORTED") for v in (None, [], "x", 0)), ("f1_runs", [], "FAIL")):
            other = gate.hvt_lvf_gate_receipt(**patched((key, value)))
            signed = harvest_replay.body_digest({k: v for k, v in other.items() if k != "sha256"})
            self.assertEqual((other["verdict"], "pvt_corner" in other, other["sha256"]), (verdict, key == "f1_runs", signed))
        for sent, allow, verdict, quarantined in ((receipt, False, "FAIL", 1), (receipt, True, "PASS", 0),
                (gate.hvt_lvf_gate_receipt(**patched(("evidence", "eda_versions", {2: "x", 10: "y"}))), True, "FAIL", 0)):
            with TemporaryDirectory() as directory:
                gate.publish_receipt(Path(directory).resolve() / "receipt.json", sent)
                summary = harvest_replay.replay([str(Path(directory).resolve())], allow_hvt_lvf=allow)
            counts = [summary["metrics"][f"{kind}_count"]
                      for kind in ("hvt_lvf_quarantined", "invalid", "unsigned", "tampered", "waveform_violation")]
            self.assertEqual((summary["verdict"], counts), (verdict, [quarantined, 0, 0, 0, 0]))
