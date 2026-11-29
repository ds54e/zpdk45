# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Check discrete lengths through the guarded symbol-format instance writer."""
import json
from pathlib import Path
import unittest

from generators.klayout.release import kit_version


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(kit_version() >= (1, 2), "thick-oxide devices require kit 1.2")
class ThickOxideInstanceLengths(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contracts = {
            name: json.loads((ROOT / "devices" / "thkox" / f"{name}.json").read_text())
            for name in ("nfet_thkox", "pfet_thkox")
        }

    def test_legal_lengths_emit_guarded_cards(self):
        from generators.symbols.testbench import instance_line

        for name, contract in self.contracts.items():
            for width, width_m in ((1000, "0.000001"), (1122.5, "0.0000011225"),
                                   (1250, "0.00000125")):
                for length, length_m in ((180, "0.00000018"), (1800, "0.0000018")):
                    with self.subTest(device=name, width=width, length=length):
                        values = {"W": width, "L": length, "NF": 1, "M": 1}
                        self.assertEqual(instance_line(contract, values, ROOT),
                                         f"X1 d g s b {name}_x w={width_m} l={length_m} nf=1 m=1")

    def test_off_list_lengths_are_refused_and_legal_length_recovers(self):
        from generators.symbols.testbench import instance_line

        for name, contract in self.contracts.items():
            values = {"W": 1122.5, "L": 180, "NF": 1, "M": 1}
            original = instance_line(contract, values, ROOT)
            for length in (182.5, 990):
                with self.subTest(device=name, length=length):
                    values["L"] = length
                    with self.assertRaisesRegex(ValueError, r"^out-of-range, off-grid or fractional geometry$"):
                        card = instance_line(contract, values, ROOT)
                        self.fail(f"unsupported length emitted {card}")
                    values["L"] = 180
                    self.assertEqual(instance_line(contract, values, ROOT), original)
