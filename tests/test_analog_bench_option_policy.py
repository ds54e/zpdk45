# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Option-card and interactive option policy of the analog bench lint."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from examples.analog.sim import benches, netlist
from models.fit import v40_lib_builder as builder

SPELLINGS = (".opt", ".opti", ".optio", ".option", ".options", ".OpT", ".OPTIO")


class OptionPolicy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schematic = netlist.render(netlist.load("inv"))
        cls.stock = {name: benches.deck(name, netlist.render(netlist.load(name.split("_")[0])))[0]
                     for name in benches.BENCHES}

    def stock_with(self, extra, bench="inv_dc"):
        text = self.stock[bench]
        head, tail = text.split(".control", 1)
        return head + extra + "\n.control" + tail

    def rejected(self, extra, code, bench="inv_dc"):
        with self.assertRaisesRegex(ValueError, "^" + code + "$"):
            benches.lint(self.stock_with(extra, bench))

    def test_stock_decks_pass(self):
        for name, text in self.stock.items():
            with self.subTest(bench=name):
                self.assertEqual(benches.lint(text, temperature=27), text)
        self.assertIn("\n.op\n", self.stock_with(".op"))  # control "op" is not an option card
        benches.lint(self.stock_with(".op"), temperature=27)

    def test_every_option_spelling_is_forbidden(self):
        for card in SPELLINGS:
            for extra in (f"{card} gmin=1e-3", f"{card}\n+ gmin=1e-3", f"{card} \\\ngmin=1e-3"):
                with self.subTest(extra=extra):
                    self.rejected(extra, "FORBIDDEN_BENCH_OPTION")
        for extra in (".opt gmin=1e-3", ".opti reltol=0.1", ".optio method=gear"):
            self.rejected(extra, "FORBIDDEN_BENCH_OPTION")

    def test_option_temperature_assignment(self):
        for extra in (".opt temp=125", ".opt\n+ temp=125", ".OPTIO TEMP=125", ".options reltol=1e-3 temp=125"):
            with self.subTest(extra=extra):
                self.rejected(extra, "EXPECTED_TEMPERATURE")

    def test_interactive_option_commands(self):
        for command in ("option gmin=1e-3", "opt gmin=1e-3", "options gmin=1e-3", "set reltol=0.1",
                        "SET reltol=0.1", "set noaskquit\n+ reltol=0.1"):
            with self.subTest(command=command):
                text = self.stock["inv_dc"].replace("run\n", "").replace(".control\n", f".control\n{command}\n")
                with self.assertRaisesRegex(ValueError, "^FORBIDDEN_BENCH_OPTION$"):
                    benches.lint(text)
        for command in ("set temp=125", "option temp=125", "opt\n+ temp=125"):
            with self.subTest(command=command):
                text = self.stock["inv_dc"].replace(".control\n", f".control\n{command}\n")
                with self.assertRaisesRegex(ValueError, "^UNSUPPORTED_BENCH_DIRECTIVE$"):
                    benches.lint(text)

    def in_control(self, command):
        return self.stock["inv_dc"].replace("dc VIN", command + "\ndc VIN", 1)

    def test_interactive_command_tokenization(self):
        # Round 2 reviewer counterexamples: comma, backslash, $-expansion, removable-card continuation.
        solver = ("option,gmin=1e-3", "set,gmin=1e-3", "option,\n+ gmin=1e-3", "\\option gmin=1e-3",
                  "\\set gmin=1e-3", "set noaskquit $numdgt gmin=1e-3", "set noaskquit\n.title foo\n+ gmin=1e-3",
                  "set noaskquit \\\\\ngmin=1e-3", "set noaskquit ; gmin=1e-3", "OPTIONS,abstol=1e-6")
        for command in solver:
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "^FORBIDDEN_BENCH_OPTION$"):
                    benches.lint(self.in_control(command))
        for command in ("set,temp=125", "option,gmin=1e-3,temp=85", "set noaskquit\n.title foo\n+ temp=125",
                        "set noaskquit \\\\\ntemp=125"):
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "^UNSUPPORTED_BENCH_DIRECTIVE$"):
                    benches.lint(self.in_control(command))

    def test_control_allowlist_rejects_shell_evasions(self):
        # ngspice's shell resolves quotes, backslashes, aliases, foreach and $ before running the command.
        solver = ("s\\et gmin=1e-3", "op\\tion gmin=1e-3", "'option' gmin=1e-3", "\"set\" gmin=1e-3",
                  "alias tune option\ntune gmin=1e-3", "alias tune option; tune gmin=1e-3",
                  "foreach suffix et\ns$suffix gmin=1e-3\nend", "foreach o option\n$o gmin=1e-3\nend",
                  "dc VIN 0 1 0.1; option gmin=1e-3", "dc VIN 0 1 0.1 $x", "let x = 'y'", "SET reltol=0.1",
                  "set reltol=0.1", "set numdgt=16", "set noaskquit gmin=1e-3", " option gmin=1e-3",
                  "* comment", "")
        for command in solver:
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "^FORBIDDEN_BENCH_OPTION$"):
                    benches.lint(self.in_control(command))
        temp = ("s\\et temp=125", "s'et' temp=125", "\"set\" temp=125", "alias tune set\ntune temp=125",
                "foreach suffix et\ns$suffix temp=125\nend", "op\\tion temp=125", "set temp=125")
        for command in temp:
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "^UNSUPPORTED_BENCH_DIRECTIVE$"):
                    benches.lint(self.in_control(command))

    def test_paired_backslash_option_cards(self):
        for extra in (".opt gmin=1e-3 \\\\\n", ".opt \\\\\ngmin=1e-3"):
            self.rejected(extra, "FORBIDDEN_BENCH_OPTION")
        self.rejected(".opt \\\\\ntemp=125", "EXPECTED_TEMPERATURE")

    def test_bare_line_separators_are_rejected(self):
        for extra in (".op\rt gmin=1e-3", ".opt\ri\n+ gmin=1e-3"):
            with self.subTest(extra=extra):
                self.rejected(extra, "UNSUPPORTED_BENCH_DIRECTIVE")
        for separator in ("\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
            with self.subTest(separator=repr(separator)):
                self.rejected(f".op{separator}t gmin=1e-3", "UNSUPPORTED_BENCH_DIRECTIVE")
        stock = self.stock["inv_dc"]
        for body in ("set temp=125", "option gmin=1e-3"):
            with self.subTest(body=body):
                text = stock.replace(".control", ".con\rtrol", 1).replace(".endc", ".en\rdc", 1)
                text = text.replace(".con\rtrol", ".con\rtrol\n" + body, 1)
                with self.assertRaisesRegex(ValueError, "^UNSUPPORTED_BENCH_DIRECTIVE$"):
                    benches.lint(text)

    def test_crlf_stock_deck_passes(self):
        text = self.stock["inv_dc"].replace("\n", "\r\n")
        self.assertEqual(benches.lint(text), text)
        with self.assertRaisesRegex(ValueError, "^FORBIDDEN_BENCH_OPTION$"):
            benches.lint(text.replace("\r\n.control", "\r\n.opt gmin=1e-3\r\n.control", 1))

    def test_device_names_equal_to_control_commands_pass(self):
        for cards in ("opt vdd 0 out 0 optline\n.model optline ltra(r=1 l=1n c=1p len=1)",
                      "set out 0 vdd 0 swmod\n.model swmod sw(ron=1k roff=1G vt=0.5)",
                      "option out 0 1k", "options out 0 1k"):
            with self.subTest(cards=cards):
                benches.lint(self.stock_with(cards))

    def test_comments_and_op_cards_pass(self):
        for extra in ("* .opt gmin=1e-3", "// .option gmin=1e-3", "$ .opt gmin=1e-3", ".op",
                      ".OP", "* set reltol=0.1"):
            with self.subTest(extra=extra):
                benches.lint(self.stock_with(extra))
        text = self.stock["inv_dc"].replace(".temp 27", ".temp 27 ; .opt gmin=1e-3", 1)
        benches.lint(text)
        benches.lint(self.stock["ota5t_op"])

    def test_live_inverter_dc_without_override(self):
        with TemporaryDirectory(prefix="option-policy-") as scratch:
            sim = builder.Ngspice(Path(scratch))
            text, meta = benches.deck("inv_dc", self.schematic, library_dir=builder.LIB_DIR)
            sim.run("-b", text)
            with (Path(scratch) / meta["waveform"]).open() as stream:
                self.assertEqual(next(stream).split(), meta["columns"])
                rows = [[float(v) for v in line.split()] for line in stream]
        first = rows[0]
        self.assertEqual(first[meta["columns"].index("input_v")], 0.0)
        self.assertAlmostEqual(first[meta["columns"].index("output_v")], 1.0, delta=0.05)
