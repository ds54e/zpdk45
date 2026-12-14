# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Mirror and cascode ordering, netlists, verdicts, publication and live proofs."""

import itertools
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from checks.analog import pcell_pair_card as card
from checks.evidence_schema import validate_receipt
from generators.analog import mirror_cascode as pcell
from generators.analog.diff_pair_cc import _layer
from generators.klayout.manifest import executable
from generators.pcells.tapvia import Inputs, ROOT
from tools.strict_io import canonical_json

SIZE = dict(W=800, L=120)

def mirror_layout(**changes):
    return dict(ref_units=2, out_units=4, dummy_units=2, has_dummies=True, diode_connected=True,
                ratio_ok=True, body_connected=True, dx_m=0, dy_m=0, devices=[]) | changes

def cascode_layout():
    units = (("X", "s", "s", "s"), ("I", "mid", "g_in", "s"), ("C", "d_out", "g_cas", "mid"))
    return dict(mid_connected=True, gates_isolated=True, has_dummies=True, equal_channels=True, body_connected=True,
                devices=[(*unit, 8e-7, 1.2e-7) for unit in units])

MOS_OPERATING_POINT = {f"@m{i}[{name}]": value for i in (1, 2) for name, value in (("id", 1e-6), ("vdsat", .05))}

def simulator(boost, bypass_boost=1.0, slope=1):
    def run(lines, ngspice):
        stack = bypass_boost if "vbypass mid d_out 0" in lines else boost
        values = {"v(gs)": .4, "v(mid)": .2}
        values.update(MOS_OPERATING_POINT)
        for source, resistance in (("vout", 1e6 * stack), ("vsingle", 1e6)):
            values |= {f"i({source})[{k}]": -(1e-6 + slope * (k - 1) * card.STEP_V / resistance) for k in range(3)}
        return values
    return run

def slopes(**deltas):
    """Simulator stub whose current changes by the given amount over one sweep."""
    def run(lines, ngspice):
        values = {"v(gs)": .4, "v(mid)": .2, "v(d_ref)": .4, "i(vsense)": 1e-6}
        values.update(MOS_OPERATING_POINT)
        for source, delta in (dict(vout=1e-9, vsingle=1e-8) | deltas).items():
            values |= {f"i({source})[{k}]": -delta if k == 2 else 0.0 for k in range(3)}
        return values
    return run

def completed(stdout, code=0, version="ngspice-44.2 :", warning=""):
    def run(command, **_):
        output = (0, version, warning) if "--version" in command else (code, stdout, "")
        return subprocess.CompletedProcess(command, *output)
    return run

class Base(unittest.TestCase):
    def setUp(self):
        (ROOT / "build").mkdir(exist_ok=True)
        self.directory = Path(self.enterContext(TemporaryDirectory(dir=ROOT / "build")))
        self.gds = self.directory / "dut.gds"

class FastTests(Base):
    def test_unit_order_and_centroids(self):
        self.assertEqual("".join(n[0] for n in pcell.unit_order(1, dummies=False)), "ORRO")
        self.assertEqual("".join(n[0] for n in pcell.unit_order(4)), "XOOOORROOOOX")
        for ratio, pattern, dummies in itertools.product((1, 2, 4), pcell.PATTERNS, (False, True)):
            order = pcell.unit_order(ratio, pattern, dummies)
            placed = pcell._build(Inputs(), "nfet_core", 800, 120, 1, order, ("G",), ("D_REF", "D_OUT"))[1]
            counts = [sum(n[0] == side for n in order) for side in "ROX"]
            self.assertEqual(counts, [2, 2 * ratio, 2 * dummies])
            ref, out = (sum(x for n, x in placed.items() if n[0] == side) / counts["RO".index(side)]
                        for side in "RO")
            self.assertEqual(ref == out, pattern == "interdigitated")
        for bad in ((3,), (True,), (2, "ABBA")):
            self.assertRaises(ValueError, lambda: pcell.unit_order(*bad))

    def test_cdl_pins_and_instances(self):
        for ratio, dummies in itertools.product((1, 2, 4), (False, True)):
            head, *cards, tail = pcell.mirror_cdl(**SIZE, ratio=ratio, dummies=dummies).splitlines()
            self.assertEqual((head, tail), (".SUBCKT current_mirror_cc D_REF D_OUT S B",
                                            ".ENDS current_mirror_cc"))
            nets = [tuple(card_line.split()[1:5]) for card_line in cards]
            self.assertEqual([nets.count(("D_REF", "D_REF", "S", "B")), nets.count(("D_OUT", "D_REF", "S", "B")),
                              nets.count(("S", "S", "S", "B"))], [2, 2 * ratio, 2 * dummies])
        head, *cards, _ = pcell.cascode_cdl(**SIZE, NF=2).splitlines()
        self.assertEqual(head, ".SUBCKT cascode_pair G_IN G_CAS D_OUT S B")
        self.assertEqual([c.split()[:5] for c in cards[1:3]],
                         [["MI0", "MID", "G_IN", "S", "B"], ["MC0", "D_OUT", "G_CAS", "MID", "B"]])
        self.assertEqual((len(cards), cards[1].split()[5:]), (4, ["nfet_core", "W=1600n", "L=120n", "NF=2", "M=1"]))
        for card_line in pcell.mirror_cdl(**SIZE, NF=2).splitlines()[1:-1]:
            self.assertEqual(card_line.split()[6:], ["W=1600n", "L=120n", "NF=2", "M=1"])
        for override in (dict(L=77), dict(W=801), dict(W=0), dict(NF=0), dict(device="nfet_hvt")):
            self.assertRaises(ValueError, lambda: pcell.cascode_cdl(**(SIZE | override)))

    def test_missing_dummy_or_wrong_ratio_fails(self):
        self.gds.write_bytes(b"stub")
        lumped = mirror_layout(has_dummies=False, dx_m=1)
        for fault in (dict(has_dummies=False), dict(ratio_ok=False), dict(diode_connected=False), dict(dx_m=1)):
            with mock.patch.object(card, "write_mirror_gds"), mock.patch.object(card, "read_mirror_gds",
                lambda path, **_: lumped if path.name == "control.gds" else mirror_layout(**fault)):
                receipt = card.mirror_pair_card(self.gds, **SIZE)
            self.assertEqual(validate_receipt(receipt)["verdict"], "FAIL", receipt)
            self.assertEqual([c["passed"] for c in receipt["negative_controls"]], [True])

    def mirror(self, run):
        self.gds.write_bytes(b"stub")
        lumped = mirror_layout(has_dummies=False, dx_m=1)
        with mock.patch.object(card, "write_mirror_gds"), mock.patch.object(
                card, "read_mirror_gds", lambda path, **_: lumped if path.name == "control.gds" else mirror_layout()), \
                mock.patch.object(card.subprocess, "run", completed("")), mock.patch.object(card, "_run", run):
            return validate_receipt(card.mirror_pair_card(self.gds, **SIZE, ngspice="stub"))

    def cascode(self, run, process=completed(""), **size):
        self.gds.write_bytes(b"stub")
        with mock.patch.object(card, "read_cascode_gds", return_value=cascode_layout()), \
                mock.patch.object(card.subprocess, "run", process), mock.patch.object(card, "_run", run):
            return validate_receipt(card.cascode_pair_card(self.gds, **SIZE, **size, ngspice="stub"))

    def test_cascode_boost_and_bypass_control(self):
        for boost, bypass, verdict in ((20, 1, "PASS"), (4.9, 1, "FAIL"), (20, 20, "FAIL")):
            receipt = self.cascode(simulator(boost, bypass))
            self.assertEqual(receipt["verdict"], verdict, receipt)
            controls = {c["control_id"]: c["passed"] for c in receipt["negative_controls"]}
            self.assertEqual(controls, {"uncalibrated_dimension": True, "cascode_bypass_short": bypass < 5})
            self.assertEqual(len(receipt["provenance"]["gds_sha256"]), 64)
        self.assertEqual(self.cascode(simulator(20), NF=2.0)["verdict"], "PASS")

    def test_simulator_failure_is_inconclusive(self):
        for process in (completed("Error: singular matrix"), completed("", code=1), completed("no values")):
            receipt = self.cascode(card._run, process)
            self.assertEqual(receipt["verdict"], "INCONCLUSIVE", receipt)
            self.assertEqual(receipt["indistinguishable_candidates"], ["verified", "unverified"])
            self.assertEqual(receipt["next_best_probe"]["probe_id"], "layout_dc")

    def test_negative_output_resistance_fails(self):
        for run in (simulator(20, slope=-1), simulator(20, bypass_boost=-1)):
            receipt = self.cascode(run)
            self.assertEqual(receipt["verdict"], "FAIL", receipt)
            self.assertIn("rout_boost", receipt["summary"])
        metrics = self.cascode(simulator(20, slope=-1))["metrics"]
        self.assertLess(max(metrics["r_out_cascode_ohm"], metrics["r_out_single_ohm"]), 0)
        self.assertGreater(metrics["rout_boost"], card.MIN_BOOST)

    def test_resistance_overflow_is_inconclusive(self):
        tiny = 5e-324
        receipts = [self.mirror(slopes(vout=tiny)), self.cascode(slopes(vout=tiny)),
                    self.cascode(slopes(vsingle=tiny)),
                    # Both resistances are finite here and only their quotient overflows.
                    self.cascode(slopes(vout=1e-310, vsingle=1.0))]
        for receipt in receipts:
            self.assertEqual(receipt["verdict"], "INCONCLUSIVE", receipt)
            self.assertIn("Non-finite", receipt["summary"])

    def test_version_error_text_is_inconclusive(self):
        banner, error = "ngspice-44.2 :", "Error: cannot read code model"
        for process in (completed("", warning=error), completed("", version=f"{banner}\n{error}")):
            receipt = self.cascode(simulator(20), process)
            self.assertEqual(receipt["verdict"], "INCONCLUSIVE", receipt)
            self.assertIn("--version", receipt["summary"])

    def test_gds_readers_reject_booleans(self):
        for read, bad in ((pcell.read_mirror_gds, dict(NF=True)), (pcell.read_mirror_gds, dict(ratio=True)),
                          (pcell.read_cascode_gds, dict(NF=True))):
            for size in ({}, SIZE):
                self.assertRaisesRegex(ValueError, "not a boolean", lambda: read(self.gds, **size, **bad))

    def test_uncalibrated_inputs_are_unsupported(self):
        for override in (dict(L=77), dict(W=0), dict(W=801), dict(ratio=3), dict(device="pfet_hvt")):
            receipt = card.mirror_pair_card(self.gds, **(SIZE | override))
            self.assertEqual(validate_receipt(receipt)["verdict"], "UNSUPPORTED", receipt)
            self.assertTrue(receipt["levers"])
        self.assertEqual(card.cascode_pair_card(self.gds, W=800, L=77)["verdict"], "UNSUPPORTED")

    def test_private_publication(self):
        record = card.cascode_pair_card(self.gds, W=800, L=77)
        out = self.directory / "receipt.json"
        self.assertEqual(card.write_receipt(out, record), record)
        self.assertEqual((out.read_bytes(), out.stat().st_mode & 0o777), (canonical_json(record), 0o600))
        self.assertRaises(FileExistsError, card.publish, out, record)
        public, private = self.directory / "public", self.directory / "private"
        for path, mode in ((public, 0o755), (private, 0o700)):
            path.mkdir()
            path.chmod(mode)
        (private / "link.json").symlink_to(out)
        (self.directory / "alias").symlink_to(private)
        for target in (public / "r.json", private / "link.json", self.directory / "alias/r.json"):
            self.assertRaises((ValueError, OSError), card.publish, target, record)
        self.assertEqual([p.name for p in private.iterdir()] + list(public.iterdir()), ["link.json"])

@unittest.skipIf(os.environ.get('ZPDK45_TEST_MODE') == 'fast', 'requires klayout and ngspice')
class LiveTests(Base):
    def edit(self, change):
        from klayout import db
        layout = db.Layout()
        layout.read(str(self.gds))
        change(db, layout, lambda name: layout.layer(*_layer(Inputs(), name)))
        layout.write(str(self.gds))

    def test_mirror_proof_and_broken_layouts(self):
        for device in ("nfet_core", "pfet_core"):
            pcell.write_mirror_gds(self.gds, **SIZE, device=device)
            original = self.gds.read_bytes()
            receipt = card.mirror_pair_card(self.gds, **SIZE, device=device)
            self.assertEqual(receipt["verdict"], "PASS", receipt)
            metrics = receipt["metrics"]
            self.assertEqual((metrics["centroid_dx_m"], metrics["centroid_dy_m"]), (0, 0))
            self.assertLessEqual(abs(metrics["ratio_error_matched"]), 1e-3)
            self.assertLessEqual(abs(metrics["ratio_error_nominal"]), .10)
            self.assertGreater(metrics["r_out_ohm"], 0)
            self.assertTrue(all(c["passed"] for c in receipt["negative_controls"]))
        pcell.write_mirror_gds(self.gds, **SIZE, device=device)
        self.assertEqual(self.gds.read_bytes(), original)
        faults = {"diode_connected": lambda db, layout, layer:
            layout.cell("current_mirror_cc_net_DIODE").shapes(layer("metal3")).clear(), "never draws": lambda db,
            layout, layer: layout.top_cell().shapes(layer("metal4")).insert(db.Box(0, 0, 300, 300))}
        for reason, change in faults.items():
            pcell.write_mirror_gds(self.gds, **SIZE)
            self.edit(change)
            receipt = card.mirror_pair_card(self.gds, **SIZE)
            self.assertEqual(receipt["verdict"], "FAIL", receipt)
            self.assertIn(reason, receipt["summary"])

    def test_cascode_proof_and_gate_short(self):
        for device, nf in itertools.product(("nfet_core", "pfet_core"), (1, 2)):
            pcell.write_cascode_gds(self.gds, **SIZE, NF=nf, device=device)
            receipt = card.cascode_pair_card(self.gds, **SIZE, NF=nf, device=device)
            self.assertEqual(receipt["verdict"], "PASS", receipt)
            self.assertGreaterEqual(receipt["metrics"]["rout_boost"], 5)
            self.assertLess(receipt["metrics"]["bypass_rout_boost"], 5)
            self.assertEqual([c["passed"] for c in receipt["negative_controls"]], [True, True])
        with self.assertRaisesRegex(ValueError, "overlap on metal3"):
            pcell.cascode_pair(**SIZE, short_bias_to_in=True)

        def short(db, layout, layer):
            low, high = (db.Region(layout.cell(f"cascode_pair_net_{n}").begin_shapes_rec(layer("metal3"))).bbox()
                         for n in ("G_IN", "G_CAS"))
            layout.top_cell().shapes(layer("metal3")).insert(db.Box(low.left, low.bottom, high.right, high.top))
        pcell.write_cascode_gds(self.gds, **SIZE)
        self.edit(short)
        receipt = card.cascode_pair_card(self.gds, **SIZE)
        self.assertEqual((receipt["verdict"], receipt["metrics"]["gates_isolated"]), ("FAIL", 0), receipt)

    def test_multifinger_cdl_matches_layout(self):
        model, ngspice = ROOT / card.MODEL_PATH, executable("ngspice")
        cases = (("current_mirror_cc", pcell.write_mirror_gds, pcell.read_mirror_gds, pcell.mirror_cdl,
                pcell.MIRROR_PINS, dict(d_ref=.6, d_out=.6)), ("cascode_pair", pcell.write_cascode_gds,
                pcell.read_cascode_gds, pcell.cascode_cdl, pcell.CASCODE_PINS, dict(g_in=.5, g_cas=.8, d_out=.8)))
        for device, (name, write, read, cdl, pins, bias) in itertools.product(("nfet_core", "pfet_core"), cases):
            write(self.gds, **SIZE, NF=2, device=device)
            rail, sign, extracted = card._deck(read(self.gds, **SIZE, NF=2, device=device), model, device)
            subcircuit = card._deck(dict(devices=[]), model, device)[2] + [
                *cdl(**SIZE, NF=2, device=device).splitlines(), f"xdut {' '.join(pins).lower()} {name}"]
            probes = [f"i(v{net})" for net in bias]
            drive = [f"v{net} {net} 0 {rail + sign * volts:.12g}" for net, volts in bias.items()]
            layout, netlist = (card._run(lines + drive + card._control(["op", f"print {' '.join(probes)}"]), ngspice)
                               for lines in (extracted, subcircuit))
            self.assertGreater(abs(layout["i(vd_out)"]), 1e-6)
            for probe in probes[-1:] if name == "cascode_pair" else probes:
                self.assertAlmostEqual(netlist[probe] / layout[probe], 1, delta=.01, msg=(device, name, probe))

    def test_split_body_well_fails(self):
        pcell.write_cascode_gds(self.gds, **SIZE, device="pfet_core")

        def cut(db, layout, layer):
            top, nwell = layout.top_cell(), layer("nwell")
            low, high = (db.Region(layout.cell(f"cascode_pair_{n}").begin_shapes_rec(layer("active"))).bbox()
                         .moved(next(i for i in top.each_inst() if i.cell.name == f"cascode_pair_{n}").trans.disp)
                         for n in ("I0", "C0"))
            self.assertLess(low.right + 10, high.left)
            well = db.Region(top.begin_shapes_rec(nwell))
            box = well.bbox()
            well -= db.Region(db.Box(low.right + 5, box.bottom, high.left - 5, box.top))
            self.assertEqual(well.merged().count(), 2)
            top.shapes(nwell).clear()
            top.shapes(nwell).insert(well)
        self.edit(cut)
        receipt = card.cascode_pair_card(self.gds, **SIZE, device="pfet_core")
        self.assertEqual((receipt["verdict"], receipt["summary"]), ("FAIL", "Failed: body_connected"), receipt)

    def test_doubled_unit_counts_fail(self):
        refs, outputs = ([f"{side}{i}" for i in range(count)] for side, count in (("R", 4), ("O", 8)))
        order = ("XL", *outputs[:4], *refs, *outputs[4:], "XR")
        with mock.patch.object(pcell, "unit_order", return_value=order):
            pcell.write_mirror_gds(self.gds, **SIZE)
        receipt = card.mirror_pair_card(self.gds, **SIZE, ratio=2)
        self.assertEqual((receipt["metrics"]["ref_units"], receipt["metrics"]["out_units"]), (4, 8), receipt)
        self.assertEqual((receipt["verdict"], receipt["summary"]), ("FAIL", "Failed: unit_ratio"), receipt)

    def test_deleted_dummy_instance_fails(self):
        def delete(db, layout, layer):
            next(i for i in layout.top_cell().each_inst() if i.cell.name == "current_mirror_cc_XL").delete()
        pcell.write_mirror_gds(self.gds, **SIZE)
        self.edit(delete)
        receipt = card.mirror_pair_card(self.gds, **SIZE)  # The unused XL cell is a second top cell.
        self.assertEqual(receipt["verdict"], "FAIL", receipt)
        self.assertIn("only top cell", receipt["summary"])

        def prune(db, layout, layer):
            layout.delete_cell(layout.cell("current_mirror_cc_XL").cell_index())
        self.edit(prune)
        receipt = card.mirror_pair_card(self.gds, **SIZE)
        self.assertEqual((receipt["verdict"], receipt["summary"]), ("FAIL", "Failed: has_dummies"), receipt)

    def test_design_rules(self):
        from tools.zpdk45_drc import generate, report_counts, run
        app = shutil.which(executable("klayout")) or shutil.which("klayout")
        rules, report = generate.load_tech(ROOT / "tech"), self.directory / "drc.lyrdb"
        for writer, nf, dummies in itertools.product((pcell.write_mirror_gds, pcell.write_cascode_gds),
                                                     (1, 2), (False, True)):
            writer(self.gds, **SIZE, NF=nf, dummies=dummies)
            run(self.gds, report, app, timeout=60)
            # The cells leave body taps and density fill to the caller.
            left = report_counts(report, rules)[0].keys() - {"PRJ.WELL.TAP.1", "PRJ.WELL.TAP.2", "PRJ.DENSITY.1"}
            self.assertEqual(left, set(), (writer.__name__, nf, dummies))
