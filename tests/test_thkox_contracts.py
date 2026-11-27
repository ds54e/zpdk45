# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Nominal thick-oxide contracts, independent of fitted models and views."""

import json
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import unittest
from unittest.mock import patch

from checks.models.thkox import bench, criteria
from models.fit.thkox import nominal


ROOT = Path(__file__).resolve().parents[1]


def read(path):
    return json.loads((ROOT / path).read_bytes())


class ThickOxideContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pair = [read(f"devices/thkox/{p}fet_thkox.json") for p in ("n", "p")]
        cls.rules = read("tech/rules.json")

    def test_class_pins_marker_and_junction_arguments(self):
        criteria.validate_classes(self.pair)
        existing = {json.loads(p.read_bytes())["name"] for pat in ("*.json", "hvt/*.json")
                    for p in (ROOT / "devices").glob(pat)}
        for i, c in enumerate(self.pair):
            self.assertEqual(c["name"], ("nfet_thkox", "pfet_thkox")[i])
            self.assertNotIn(c["name"], existing)
            self.assertEqual(c["width_semantics"], "per_finger")
            self.assertEqual(c["layout"]["well"], ("pwell", "nwell")[i])
            self.assertEqual(c["layout"]["tap_implant"], ("pimplant", "nimplant")[i])
            self.assertEqual(c["layout"]["channel_implant"], ("nimplant", "pimplant")[i])
            self.assertEqual(c["terminals"][-1]["layer"], c["layout"]["well"])
            self.assertEqual(set(c["layers"]) & {"thkox", "vtg", "vth"}, {"thkox"})
            self.assertEqual(set(c["spice_arguments"]), {"w", "l", "nf", "m", "as", "ad", "ps", "pd"})
        for field in ("name", "layout_class", "cdl_class", "spice_model", "spice_wrapper", "terminals"):
            bad = deepcopy(self.pair)
            bad[1][field] = list(reversed(bad[1][field])) if field == "terminals" else bad[0][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                criteria.validate_classes(bad)

    def test_full_drawn_domain_and_refusals(self):
        for c in self.pair:
            for length in (180, 1800):
                for half_nm in range(2000, 2501, 5):
                    criteria.validate_geometry(c, dict(W=half_nm/2, L=length, NF=1, M=1), self.rules)
            for field, bad in [("L", 182.5), ("L", 179.9), ("W", 997.5), ("W", 1252.5),
                               ("W", 1001), ("W", float("nan")), ("NF", True), ("NF", 1.5),
                               ("NF", 2), ("M", 0), ("M", 2), ("dummy", 1)]:
                params = dict(W=1000, L=180, NF=1, M=1)
                params[field] = bad
                with self.subTest(field=field, value=bad), self.assertRaises(ValueError):
                    criteria.validate_geometry(c, params, self.rules)

    def test_actual_voltages_and_net_identity(self):
        for c, sign, tie in zip(self.pair, (1, -1), ("ground", "VDDIO")):
            base = Decimal("0") if sign == 1 else Decimal("1.8")
            nets = dict(D="drain", G="gate", S=tie, B=tie)
            def check(g, d, *, wires=nets, source=base, body=base, **settings):
                args = dict(mode="unloaded settled DC", supply=1.8, temperature=27)
                args.update(settings)
                volts = dict(G=base + sign * Decimal(str(g)), D=base + sign * Decimal(str(d)),
                             S=source, B=body)
                criteria.validate_bias(c, wires, volts, **args)

            for point in [(0, .1), (.01, .1), (1.8, .1), (1.8, 0), (1.8, .01),
                          (1.8, 1.8), (1, 1.8), (0, 1.8)]:
                check(*point)
            for point in [(.9, .9), (1, .9), (0, 1.799), (.001, 1.8), (1.801, .1),
                          (1.8, 1.801), (-.001, .1), (1.8, -.001)]:
                with self.subTest(point=point), self.assertRaises(ValueError):
                    check(*point)
            for overrides in [dict(wires=dict(nets, B="core")), dict(wires=dict(nets, B=None)),
                              dict(wires=dict(nets, D="ground")), dict(wires=dict(nets, G="VDDIO")),
                              dict(wires=dict(nets, D="gate")),
                              dict(body=base + Decimal(".1")), dict(source=1, body=1),
                              dict(mode="transient"), dict(mode="power sequence"), dict(supply=1),
                              dict(temperature=28)]:
                with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                    check(1.8, 0, **overrides)

    def test_unloaded_measurement_refuses_external_current_paths(self):
        current = 'Iaux d s DC 1e-9'

        def insert(text, card):
            return text.replace('.control\n', card + '\n.control\n', 1)

        for contract, polarity, rail in zip(self.pair, 'np', ('ground', 'VDDIO'), strict=True):
            width, length = 1000, 180
            oxide = nominal.target(polarity)[0]
            devices = bench.circuit(contract, width, length, bench.libraries(Path('lib')))
            clean = bench.deck(contract, devices, oxide)
            driven = insert(clean, current)
            restored = driven.replace(current + '\n', '', 1)
            self.assertEqual(restored, clean)

            bias = contract['bench']
            source = Decimal(str(bias['source_and_body_V']))
            drain = Decimal(str(bias['slices']['transfer_VDS_V']))
            tied = float(source)
            voltages = [float(source + drain), tied, tied, tied, bias['supply_V'], bias['temperature_C']]
            for text in (clean, driven):
                nets = bench.terminal_nets(text, contract)
                self.assertEqual(nets, dict(D='d', G='g', S=rail, B=rail))
                self.assertEqual(bench.operating_point(contract, nets, voltages), (Decimal(0), drain))

            duplicate = next(line for line in clean.splitlines() if line.startswith('Vd '))
            cases = [
                ('clean', clean, None),
                ('current source', driven, 'unexpected unloaded bench element Iaux'),
                ('resistive shunt', insert(clean, 'Raux d s 1e9'), 'unexpected unloaded bench element Raux'),
                ('current source after .endc', clean.replace('.endc\n', '.endc\nIaux d s 1e-9\n', 1),
                 'unexpected unloaded bench card Iaux'),
                ('resistive shunt after .endc', clean.replace('.endc\n', '.endc\nRaux d s 1e9\n', 1),
                 'unexpected unloaded bench card Raux'),
                ('duplicate ammeter', insert(clean, duplicate.lower()), 'duplicate unloaded bench element vd'),
                ('missing witness', clean.replace('Btemp celsius 0 v=temper\n', '', 1),
                 r'missing unloaded bench element\(s\): btemp'),
                ('restored', restored, None),
                ('commented source', insert(clean, '  * ' + current), None),
                ('commented footer', clean.replace('.endc\n', '.endc\n\n  * ' + current + '\n', 1), None),
            ]
            for case, text, diagnostic in cases:
                with self.subTest(polarity=polarity, case=case), patch.object(
                        bench, 'execute', side_effect=RuntimeError('reached simulator stand-in')) as execute:
                    directory = Path('unused')
                    if diagnostic is None:
                        with self.assertRaisesRegex(RuntimeError, 'reached simulator stand-in'):
                            bench.measure(None, directory, contract, text, width, length, oxide)
                        execute.assert_called_once_with(None, directory, text)
                    else:
                        with self.assertRaisesRegex(ValueError, diagnostic):
                            bench.measure(None, directory, contract, text, width, length, oxide)
                        execute.assert_not_called()
