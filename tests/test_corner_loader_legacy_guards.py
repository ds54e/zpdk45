# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Legacy corner library guards: strict line endings, directives and section balance."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from models.corner.loader import CARD_SHA256, verify_base

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = ROOT / "models/lib/zpdk45_corner.lib"
CARD = '.lib "card.lib" tt'
BS = "\\" * 2


class LegacyCornerGuardTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.work / "card.lib").write_bytes(SHIPPED.with_name("zpdk45.lib").read_bytes())
        (self.work / "card dir").mkdir()
        (self.work / "card dir/card.lib").write_bytes((self.work / "card.lib").read_bytes())
        self.library = self.work / "libs.tech/ngspice/zpdk45_corner.lib"
        self.library.parent.mkdir(parents=True)
        (self.library.parent / "card.lib").write_bytes((self.work / "card.lib").read_bytes())

    def verify(self, text):
        self.library.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
        return verify_base(self.library, self.work)

    def reject(self, text):
        with self.assertRaises(ValueError):
            self.verify(text)

    def test_positive_controls(self):
        self.assertEqual(verify_base(SHIPPED), CARD_SHA256)
        lf = f".lib ff\n{CARD}\n.endl ff\n"
        two = f".lib ff\n{CARD}\n.endl\n.lib ss\n{CARD}\n.ENDL SS\n"
        spaced = f'.lib ff\n.lib "{self.work}/card dir/card.lib" tt\nRpair n 0 \\\\\n1k\nRplus n 0\n+ 1k\n.endl ff\n'
        for text in (lf, lf.replace("\n", "\r\n"), two, spaced, "﻿" + lf, f"* note\n.title t\n{lf}.end\n"):
            with self.subTest(text=text):
                self.assertEqual(self.verify(text), CARD_SHA256)

    def test_line_separators(self):
        for sep in ("\r", "\f", "\v", "\x1c", "\x1d", "\x1e", "\u0085", " ", " "):
            with self.subTest(sep=repr(sep)):
                self.reject(f".lib ff\n* note{sep}.model bad NMOS\n{CARD}\n.endl ff\n")
        self.reject(f".lib ff\r{CARD}\r.endl ff\r")
        self.reject(f".lib ff\n{CARD}\n.endl ff\r\r\n")
        self.reject(f".lib ff\n{CARD}\r\n.endl ff\n\r")

    def test_directives(self):
        subckt = ".subckt nfet_core_x d g s b\nM1 d g s b nfet_core delvto=+0.5 mulu0=10\n.ends"
        for extra in (subckt, ".param vshift=0.5", ".opt gmin=1e-3", ".options gmin=1e-3", ".alter", ".func f(x) {x}",
                      ".control", ".endc", ".csparam a=1", ".global vdd", ".temp 100", ".ic v(n)=1", ".nodeset v(n)=1",
                      ".meas tran x max v(n)", ".save all", ".print tran v(n)", ".wrdata out v(n)", ".tran 1n 1u",
                      ".dc vin 0 1 0.1", ".ac dec 10 1 1k", ".op", ".model x NMOS", ".inc rogue.lib",
                      "\x01.param a=1", "\x80.param a=1"):
            with self.subTest(extra=extra):
                self.reject(f".lib ff\n{CARD}\n{extra}\n.endl ff\n")
                self.reject(f"{extra}\n.lib ff\n{CARD}\n.endl ff\n")

    def test_devices(self):
        for card in ("M1 d g s b nfet_core delvto=+0.5", "X1 d g s b nfet_core_x", "m1 d g s b n", "\x01X1 d g s b n"):
            with self.subTest(card=card):
                self.reject(f".lib ff\n{CARD}\n{card}\n.endl ff\n")

    def test_section_balance(self):
        for text in (f".lib ff\n{CARD}\n.endl ss\n", f".lib ff\n{CARD}\n", f"{CARD}\n", f".lib ff\n.endl\n{CARD}\n",
                     f".lib ff\n.lib ss\n{CARD}\n.endl ss\n.endl ff\n", f".lib ff\n{CARD}\n.endl ff\n.endl ff\n",
                     f".endl ff\n.lib ff\n{CARD}\n.endl ff\n", f".lib ff\n{CARD}\n.endl ff extra\n",
                     f".lib ff\n{CARD}\n.endl ff\n+ .param a=1\n",
                     f".lib ff\n{CARD}\n.endl ff \\\\\n", ".lib ff\n.endl ff\n",
                     f".lib ff\n{CARD}\n.endl ff\n.lib ss\n"):
            with self.subTest(text=text):
                self.reject(text)

    def test_directive_names_are_exact(self):
        lf = f".lib ff\n{CARD}\n.endl ff\n"
        for text in (f".TiTlE Boundary probe\n{lf}.END\n", f".title\tx\n{lf}.end trailing\n"):
            with self.subTest(text=text):
                self.assertEqual(self.verify(text), CARD_SHA256)
        for extra in (".TiTlEx extra", ".titles", ".end\u00a0comment", ".end\x1ffoo", ".endx", ".libfoo",
                      ".endlgarbage",
                      ".lib\x1fff", ".title\u00a0x"):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ValueError, "^unexpected directive in corner library$"):
                    self.verify(f".lib ff\n{CARD}\n{extra}\n.endl ff\n")

    def test_continuations_cannot_consume_structure(self):
        head, close, res = ".lib ff", ".endl ff", "Rprobe probe 0 1k"
        cases = {
            "continued close": [head, CARD, f"{res} {BS}", close],
            "continued close after # comment": [head, CARD, res, f"# note {BS}", close],
            "continued close after ; comment": [head, CARD, res, f"; note {BS}", close],
            "continued close after // comment": [head, CARD, res, f"// note {BS}", close],
            "continued opener": [f"{res} {BS}", head, CARD, close],
            "continued include": [head, f"{res} {BS}", CARD, close],
            "continued include after comment": [head, res, f"; note {BS}", CARD, close],
            "continued blank line": [head, CARD, f"{res} {BS}", "", close],
            "continued whitespace line": [head, CARD, f"{res} {BS}", "  ", close],
            "continued comment line": [head, CARD, f"{res} {BS}", "* c", close],
            "continued title": [head, CARD, f"{res} {BS}", ".title x", close],
            "chained continuation": [head, CARD, f"{res} {BS}", f"2k {BS}", close],
            "early EOF": [head, CARD, res, "@", close],
            "indented early EOF": [head, CARD, res, " \t@x", close],
            "prefixed early EOF": [head, CARD, res, "\x01@", close],
        }
        for label, cards in cases.items():
            with self.subTest(case=label):
                self.reject("\n".join(cards) + "\n")
        for cards in ([".lib ff", CARD, "Rp n 0 1k", f"* c {BS}", ".endl ff"],
                      [".lib ff", CARD, "Rp n 0", f"{BS}", "1k", ".endl ff"],
                      [".lib ff", CARD, "Rp n 0 1k", "* @x", ".endl ff"]):
            with self.subTest(cards=cards):
                self.assertEqual(self.verify("\n".join(cards) + "\n"), CARD_SHA256)

    def test_prefixed_structure_gets_no_credit(self):
        base = [".lib ff", CARD, ".endl ff"]
        for prefix in ("\x01", "\x1f", "\x80", "\u00e9", "\u00a0"):
            for index in range(3):
                cards = list(base)
                cards[index] = prefix + cards[index]
                with self.subTest(prefix=repr(prefix), index=index):
                    self.reject("\n".join(cards) + "\n")

    def test_ngspice_parity(self):
        tool = shutil.which("ngspice")
        if tool is None:
            self.skipTest("ngspice is not on PATH")
        (self.work / "probe.cir").write_text(
            "probe\n.lib corner.lib ff\nV1 n 0 1\n.control\nop\nprint i(v1)\nquit\n.endc\n.end\n")
        res = "Rp n 0 1k"
        cases = (
            (True, [".lib ff", CARD, res, ".endl ff"]),
            (True, [".lib ff", CARD, "Rp n 0", f"{BS}", "1k", ".endl ff"]),
            (False, [".lib ff", CARD, f"{res} {BS}", ".endl ff"]),
            (False, [".lib ff", f"{res} {BS}", CARD, ".endl ff"]),
            (False, [".lib ff", CARD, res, "@", ".endl ff"]),
            (False, [".lib ff", CARD, "\u00e9.endl ff"]),
            (False, [".lib ff", CARD, ".end\x1ffoo", ".endl ff"]),
            (False, [".lib ff", "\u00e9" + CARD, ".endl ff"]),
        )
        for good, cards in cases:
            with self.subTest(cards=cards):
                text = "\n".join(cards) + "\n"
                (self.work / "corner.lib").write_text(text, encoding="utf-8")
                done = subprocess.run([tool, "-n", "-b", "probe.cir"], cwd=self.work, capture_output=True, text=True,
                                      errors="replace", timeout=20)
                self.assertEqual(done.returncode == 0 and "i(v1) =" in done.stdout, good, done.stdout + done.stderr)
                if good:
                    self.assertEqual(verify_base(self.work / "corner.lib", self.work), CARD_SHA256)
                else:
                    with self.assertRaises(ValueError):
                        verify_base(self.work / "corner.lib", self.work)

    def test_physical_comment_continuation(self):
        base = [".lib ff", CARD, ".endl ff"]
        for prefix in ("\x01", "\u00a0", "\u00e9"):
            for comment in ("*", "$"):
                for index in range(3):
                    cards = list(base)
                    cards.insert(index, f"{prefix}{comment} note {BS}")
                    with self.subTest(prefix=repr(prefix), comment=comment, index=index):
                        self.reject("\n".join(cards) + "\n")
        for indent in (" ", "\t", " \t "):
            for comment in ("*", "$"):
                with self.subTest(indent=repr(indent), comment=comment):
                    cards = [".lib ff", CARD, f"{indent}{comment} note {BS}", ".endl ff"]
                    self.assertEqual(self.verify("\n".join(cards) + "\n"), CARD_SHA256)

    def test_ngspice_nfet_core_deck(self):
        tool = shutil.which("ngspice")
        if tool is None:
            self.skipTest("ngspice is not on PATH")
        deck = "probe\n.lib corner.lib ff\nV1 d 0 0.5\nVg g 0 0.8\nM1 d g 0 0 nfet_core W=1u L=120n\n.control\nop\n"
        deck += "print i(v1)\nquit\n.endc\n.end\n"
        (self.work / "probe.cir").write_text(deck)
        for indent in (" ", "\t"):
            with self.subTest(indent=repr(indent)):
                cards = [".lib ff", CARD, f"{indent}* note {BS}", ".endl ff"]
                (self.work / "corner.lib").write_text("\n".join(cards) + "\n", encoding="utf-8")
                done = subprocess.run([tool, "-n", "-b", "probe.cir"], cwd=self.work, capture_output=True, text=True,
                                      errors="replace", timeout=20)
                self.assertTrue(done.returncode == 0 and "i(v1) =" in done.stdout, done.stdout + done.stderr)
                self.assertEqual(verify_base(self.work / "corner.lib", self.work), CARD_SHA256)
        for prefix in ("\x01", "\u00a0"):
            with self.subTest(prefix=repr(prefix)):
                cards = [f"{prefix}* note {BS}", ".lib ff", CARD, ".endl ff"]
                (self.work / "corner.lib").write_text("\n".join(cards) + "\n", encoding="utf-8")
                done = subprocess.run([tool, "-n", "-b", "probe.cir"], cwd=self.work, capture_output=True, text=True,
                                      errors="replace", timeout=20)
                self.assertFalse(done.returncode == 0 and "i(v1) =" in done.stdout, done.stdout + done.stderr)
                with self.assertRaises(ValueError):
                    verify_base(self.work / "corner.lib", self.work)
