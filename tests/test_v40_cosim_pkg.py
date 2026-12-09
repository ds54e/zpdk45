# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Regression coverage for deterministic injection and calibrated co-simulation."""

from dataclasses import replace
import json
import math
import os
from pathlib import Path
import random
import struct
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest

import numpy as np
from unittest.mock import patch
from uuid import UUID

from checks.common import ROOT
from generators.cosim import engine, equivalence as eq, pwl
from generators.klayout.manifest import executable
from models.mc import generate
from models.mc import v40_injector as mc
from tools import zpdk45_mc


OVERLAPPING_PACKETS = (
    pwl.ChargePacket("a", 2e-12, 3e-12, 6e-12, 6e-15),
    pwl.ChargePacket("b", 9e-12, 1e-12, 1e-12, 2e-15),
)


def transistor(i, polarity="n", copy=0):
    device = mc.Device(UUID(int=43), UUID(int=i), copy, i % 97, i // 97)
    return mc.Mosfet(device, polarity, (f"out{i}", f"in{i}", "0", "0"), 120e-9, 50e-9)


class InjectionTests(unittest.TestCase):
    def test_reference_scales(self):
        variation = json.loads((ROOT/'tech/variation.json').read_bytes())
        data = generate.load(ROOT)
        for corner in data['cross']:
            for p, z in zip("np", (1, -1), strict=True):
                diagonal = data['diagonal'][corner][p]
                ratios = generate.ratios(data, p, corner)
                for nm in (50, 120, 400):
                    row = variation['local']['mos'][p+'fet_core']['by_drawn_length_nm'][str(nm)]
                    kv, kb, c, r = (generate.interpolate(terms, nm) for terms in (diagonal['vt'], diagonal['beta'], *ratios))
                    for w in (120, 480):
                        mos = replace(transistor(1, p), width_m=w*1e-9, length_m=nm*1e-9)
                        pair = [mos, replace(mos, device=replace(mos.device, copy_k=1))]
                        area = math.sqrt(2*w*nm*1e-6)
                        sv, sm = row['A_VT_mv_um']*.001/(kv*area), r*row['A_beta_pct_um']*.01/(kb*area)
                        def difference(a_draw, b_draw):
                            with patch.object(mc, 'local_normals', return_value=[a_draw, b_draw]):
                                a, b = mc.mc_draws(pair, 13, corner=corner, wafer_origin_mm=(0., 0.))
                            return np.array([a[0]-b[0], np.log(a[1]/b[1])])
                        np.testing.assert_allclose(difference((0, 1), (0, 0)), [-c*sm, sm], rtol=2e-14)
                        single = difference((1, z), (0, 0))
                        np.testing.assert_allclose(single, [sv-c*sm*z, sm*z], rtol=2e-14)
                        paired = difference((2**-.5, z*2**-.5), (-2**-.5, -z*2**-.5))
                        np.testing.assert_allclose(paired, single*math.sqrt(2), rtol=2e-14)

        family = variation['local']['mos']['nfet_core']
        family.update(family.pop('by_drawn_length_nm')['50'])
        with self.assertRaisesRegex(ValueError, 'nfet_core.*by_drawn_length_nm'):
            zpdk45_mc.build_deck([], 'tt', 13, variation, terminals={}, wafer_origin_mm=(0., 0.))

    def test_spatial_sign_and_missing_geometry(self):
        n = transistor(1)
        p = replace(n, device=replace(n.device, copy_k=1), polarity="p")
        with self.assertRaisesRegex(ValueError, "Mosfet.*flat config"):
            mc.mc_draws([n.device], 42)
        with self.assertRaisesRegex(ValueError, "wafer_origin_mm"):
            mc.injected_cards([n], 42)
        for nm in (52.5, 80):
            with self.assertRaisesRegex(ValueError, "drawn length"):
                mc.injected_cards([replace(n, length_m=nm*1e-9)], 42, wafer_origin_mm=(0., 0.))
        with patch.object(mc, "local_normals", return_value=[(0., 0.)]*2):
            a, b = mc.mc_draws([n, p], 42, wafer_origin_mm=(0., 0.))
            shifted, _ = mc.mc_draws([n, p], 42, wafer_origin_mm=(2., 1.))
        self.assertNotEqual(a[0], 0.)
        self.assertEqual(a[0], -b[0])
        self.assertAlmostEqual(shifted[0]-a[0], .05e-3)

    def test_injected_binary64_bits_are_invariant_to_order_and_added_digital_cells(self):
        analog = [transistor(i) for i in range(1, 10_001)]
        digital = []
        for cell in range(25_000):
            output, gate = f"digital_out{cell}", f"digital_in{cell}"
            for offset, polarity, rail in ((0, "n", "0"), (1, "p", "digital_vdd")):
                row = transistor(10_001 + 2 * cell + offset, polarity)
                digital.append(replace(row, nodes=(output, gate, rail, rail)))
        shuffled = analog.copy()
        random.Random(12).shuffle(shuffled)
        expanded = shuffled + digital
        random.Random(25).shuffle(expanded)
        tables = [mc.injected_cards(rows, 42, corner="ss", wafer_origin_mm=(0., 0.)) for rows in (analog, shuffled, expanded)]

        def bits(card):
            return struct.unpack(">QQ", struct.pack(">dd", *(float(term.split("=")[1])
                                                            for term in card.split()[-2:])))

        for table in tables[1:]:
            differences = sum((a ^ b).bit_count() for key, card in tables[0].items()
                              for a, b in zip(bits(card), bits(table[key]), strict=True))
            self.assertEqual(differences, 0)
        self.assertEqual(len(tables[2]), 60_000)

    def test_physical_copies_and_invalid_inputs(self):
        a, b = transistor(1), transistor(1, copy=1)
        draws = mc.mc_draws([a.device, b.device], 42, config=mc.VARIATION_DEFAULTS)
        self.assertNotEqual(tuple(draws[0]), tuple(draws[1]))
        local_off = dict(local_delvto_v=0., local_log_mulu0=0.)
        spatial = mc.mc_draws([a.device, b.device], 42, config=local_off)
        self.assertEqual(tuple(spatial[0]), tuple(spatial[1]))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            mc.injected_cards([a, a], 42)
        with self.assertRaisesRegex(ValueError, "finite"):
            mc.mc_draws([replace(a.device, x=math.nan)], 42, config=mc.VARIATION_DEFAULTS)
        with self.assertRaisesRegex(ValueError, "length_um"):
            mc.mc_draws([a.device], 42, config={"length_um": 0.})
        for row in (replace(a, length_m=49e-9), replace(a, width_m=91e-9), replace(a, nf=2)):
            with self.assertRaisesRegex(ValueError, "core dimensions"):
                mc.injected_cards([row], 42)
        with self.assertRaisesRegex(ValueError, "random functions"):
            mc.run_injected([a], mc.Configuration(42), circuit=("Bbias in1 0 V=agauss(1,1,1)",))

    def test_nonce_and_duplicate_subcircuit_are_refused(self):
        core, config = mc.load_core("ss"), mc.Configuration(12)
        points = mc.sweep_points(0x134ABC)
        refs = [(-1e-5, 1e-5, -2e-5)] * len(points)
        listing = ["  1 : xn dn gn 0 0 probe_n", "  2 : xp dp gp supply supply probe_p"]
        listing += [f"  {n} : .model {p}fet_core.1 level=54 diomod=1 )" for n, p in ((3, "n"), (4, "p"))]

        def run(*, shift_nonce=False, stderr=""):
            log = listing.copy()
            shifts = mc.sweep_points(0x134ABD if shift_nonce else 0x134ABC)
            for point, shift in zip(points, shifts, strict=True):
                values = (point.tag, *refs[0], -1e-5, -4e-5, 1., 27., 90e-9, 50e-9,
                          points[0].tag, 1., 1., shift.canary_shift)
                log.extend((mc.SAMPLE_MARKER, *(f"{name} = {value:.17g}"
                                                for name, value in zip(mc.SAMPLE, values, strict=True))))
            return CompletedProcess([], 0, "\n".join(log), stderr)

        self.assertEqual(len(mc.verify_sentinel(run(), core, config, points, refs)), 3)
        with self.assertRaisesRegex(ValueError, "canary shift"):
            mc.verify_sentinel(run(shift_nonce=True), core, config, points, refs)
        with self.assertRaisesRegex(ValueError, r"redefinition of \.subckt"):
            mc.verify_sentinel(run(stderr="Warning: redefinition of .subckt probe_n"), core, config, points, refs)


class PwlTests(unittest.TestCase):
    def test_charge_in_serialized_source(self):
        packets = (pwl.ChargePacket("a", 0., 1e-12, 4e-12, 2e-15),
                   pwl.ChargePacket("b", 1e-12, 1e-12, 4e-12, 3e-15),
                   pwl.ChargePacket("c", 1e-12, 1e-12, 4e-12, 8e-15),
                   pwl.ChargePacket("d", 9e-12, 1e-12, 2e-12, 2e-15))
        source, points = pwl.current_source(packets, 15e-12)
        native = tuple(tuple(map(float, line[2:].split())) for line in source.splitlines()[1:-1])
        self.assertEqual(points, native)
        charge = sum(packet.charge_c for packet in packets)
        self.assertLessEqual(abs(pwl.integral(native) / charge - 1), 1e-6)
        self.assertEqual(dict(points)[6e-12], 0.)
        for packet in packets:
            self.assertLessEqual(abs(pwl.integral(pwl.synthesize([packet])) / packet.charge_c - 1), 1e-6)
        with self.assertRaisesRegex(ValueError, "beyond"):
            pwl.current_source(packets, 2e-12)
        with self.assertRaisesRegex(ValueError, "invalid"):
            pwl.synthesize([replace(packets[0], charge_c=-1.)])

    def test_coincident_endpoints_have_one_knot(self):
        points = pwl.synthesize(OVERLAPPING_PACKETS)
        self.assertEqual([round(t * 1e12, 12) for t, _ in points], [0, 2, 5, 9, 10, 11])
        self.assertEqual(points[-1][1], 0.)
        self.assertLessEqual(abs(pwl.integral(points) / 8e-15 - 1), 1e-6)

    @unittest.skipIf(os.environ.get("ZPDK45_TEST_MODE") == "fast", "requires pinned ngspice")
    def test_overlapping_packets_run_and_deliver_charge(self):
        binary = Path(executable("ngspice"))
        mc.pinned_version(binary)
        source, _ = pwl.current_source(OVERLAPPING_PACKETS, 20e-12)
        root = ROOT / "build"
        root.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=root) as work:
            cards = ("Vrail rail 0 1", "Vsense rail vdd_local 0", source)
            (time, current), _ = engine.transient(binary, Path(work), cards, ("i(vsense)",),
                                                  1e-15, 20e-12)
        charge = math.fsum((b - a) * (left + right) / 2
                           for a, b, left, right in zip(time[:-1], time[1:],
                                                        current[:-1], current[1:], strict=True))
        self.assertLessEqual(abs(charge / 8e-15 - 1), 1e-6)


class CosimTests(unittest.TestCase):
    def test_xspice_refuses_table_in_directory_or_startup(self):
        with TemporaryDirectory() as name:
            path = Path(name)
            table = path / "table.cm"
            table.touch()
            with self.assertRaisesRegex(ValueError, r"GPL table\.cm"):
                engine.run(None, backend="xspice", cm_dir=path)
            table.unlink()
            (path / "spinit").write_text("codemodel /code/table.cm\n")
            with self.assertRaisesRegex(ValueError, r"GPL table\.cm"):
                engine.codemodels(path)
            (path / "spinit").unlink()
            for model in engine.CM_NAMES:
                (path / model).touch()
            (path / "other.cm").touch()
            self.assertEqual(tuple(file.name for file in engine.codemodels(path)), engine.CM_NAMES)

    def test_ledger_calibrates_admits_and_refuses_outside_domain(self):
        cases = tuple(eq.benchmark_case(corner, (1e-16, 2e-15)) for corner in engine.CORNERS)
        axis = (0., 10e-12, 20e-12, 30e-12)
        zeros, ones = (0.,) * 4, (1.,) * 4
        signal = (0., 0., 1., 1.)
        reference = engine.Trace(axis, signal, ones, zeros, zeros, zeros, signal, ones)
        reduced = replace(reference, victim_v=(0., .001, 0., 0.))

        def fake_run(circuit, *, flat=False, **options):
            return engine.Simulation(reference if flat else reduced, 100 if flat else 5, 0., "44.2")

        with patch.object(engine, "simulate_circuit", side_effect=fake_run):
            ledger = eq.calibrate(cases, eq.BENCHMARK_BOUNDS, expected_edges=1)
            ledger = eq.EquivalenceLedger.from_json(ledger.json())
            self.assertEqual([row.speedup for row in ledger.corners], [20.] * 3)
            self.assertEqual(ledger.row("ss").errors.victim_v, .001)
            self.assertEqual(engine.run(cases[0], ledger=ledger).trace, reduced)
            for case in (replace(cases[0], input_slew_s=1e-9), replace(cases[0], kickback_limit_v=.1)):
                with self.assertRaisesRegex(ValueError, "exceeds calibrated"):
                    engine.run(case, ledger=ledger)
            with self.assertRaisesRegex(ValueError, "circuit differs"):
                engine.run(replace(cases[0], step_s=2e-12), ledger=ledger)
        with self.assertRaisesRegex(ValueError, "measured kickback"):
            ledger.verify_trace(cases[0], replace(reduced, disturbed_v=(0., .05, 0., 0.)))
        with self.assertRaisesRegex(ValueError, "measured input slew"):
            ledger.verify_trace(cases[0], replace(reduced, time_s=(0., 1e-10, 2e-10, 3e-10)))
        with self.assertRaisesRegex(ValueError, "exactly tt, ss and ff"):
            eq.calibrate(cases[:2], eq.BENCHMARK_BOUNDS, expected_edges=1)

    def test_closed_loop_bsource_is_supply_dependent(self):
        lines = "\n".join(eq.behavioral_latches())
        self.assertIn("V(vdd_local)*(V(q)<0.5*V(vdd_local))", lines)
        self.assertEqual(lines.count("pow(V(vdd_local)/0.95,2)"), 2)
        self.assertEqual(lines.count("V(vdd_local)*min"), 2)
