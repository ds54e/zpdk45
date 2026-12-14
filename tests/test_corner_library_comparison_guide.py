# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the corner library comparison recipe with a recording generator."""

import os
from pathlib import Path
import tempfile
import unittest

from checks.guide.pages import SHELL
from models.corner.loader import CARD_SHA256, verify_base
from tests.hvt_fit_fixture import guarded_run


# Loaded comparison recipes and failure stubs took up to 0.557 s. Use the 2 s floor.
REPLAY_SECONDS = 2

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "models/corner/README.md"
SHIPPED = Path("models/lib/zpdk45_corner.lib")
BUILD_COPY = Path("build/zpdk45_corner.lib")


class CornerLibraryComparisonGuideTests(unittest.TestCase):
    def setUp(self):
        opening = GUIDE.read_text(encoding="utf-8").split("\n## ", 1)[0]
        blocks = SHELL.findall(opening)
        self.assertEqual(len(blocks), 1, "Expected one shell block in the corner library instructions")
        self.script, = blocks

        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.shipped_bytes = (ROOT / SHIPPED).read_bytes()
        self.shipped = self.work / SHIPPED
        self.shipped.parent.mkdir(parents=True)
        self.shipped.write_bytes(self.shipped_bytes)
        self.build_copy = self.work / BUILD_COPY
        self.payload = self.work / "generated.lib"
        self.payload.write_bytes(self.shipped_bytes)

        python = self.work / "python"
        python.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$@" > python.args\n'
            'if [ "$GENERATOR_STATUS" -ne 0 ]; then exit "$GENERATOR_STATUS"; fi\n'
            'cp generated.lib "$4"\n',
            encoding="utf-8",
        )
        python.chmod(0o755)

    def replay(self, *, generator_status=0):
        result = guarded_run(
            ["/bin/sh", "+e", "-c", self.script],
            cwd=self.work,
            env={
                "PATH": f"{self.work}{os.pathsep}{os.defpath}",
                "GENERATOR_STATUS": str(generator_status),
            },
            capture_output=True,
            text=True,
            timeout=REPLAY_SECONDS, operation='corner library comparison recipe',
        )
        self.assertEqual(
            (self.work / "python.args").read_text(encoding="utf-8").splitlines(),
            ["-m", "models.corner.generate", "--output", str(BUILD_COPY)],
        )
        self.assertEqual(self.shipped.read_bytes(), self.shipped_bytes)
        return result

    def test_matching_copy_succeeds_silently(self):
        result = self.replay()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout + result.stderr, "")
        self.assertEqual(self.build_copy.read_bytes(), self.shipped_bytes)

    def test_one_changed_byte_fails_comparison(self):
        changed = self.shipped_bytes[:-1] + bytes([self.shipped_bytes[-1] ^ 1])
        self.payload.write_bytes(changed)
        result = self.replay()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.build_copy.read_bytes(), changed)

    def test_failed_generator_with_old_matching_copy_fails_recipe(self):
        self.build_copy.parent.mkdir()
        self.build_copy.write_bytes(self.shipped_bytes)
        result = self.replay(generator_status=7)
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertEqual(self.build_copy.read_bytes(), self.shipped_bytes)


class VerifyCornerBaseTests(unittest.TestCase):
    def test_shipped_embedded_library(self):
        self.assertEqual(verify_base(ROOT / SHIPPED), CARD_SHA256)

    def test_legacy_tt_includes(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library = work / "libs.tech/ngspice" / SHIPPED.name
        sibling = library.with_name("card.lib")
        sibling.parent.mkdir(parents=True)
        sibling.write_bytes((ROOT / SHIPPED).with_name("zpdk45.lib").read_bytes())
        spaced = work / "card.lib ss suffix" / sibling.name
        spaced.parent.mkdir()
        spaced.write_bytes(sibling.read_bytes())
        paths = (sibling.name, f'"{sibling.name}"', f'"{spaced}"', f"'{spaced}'")
        for path in paths:
            with self.subTest(path=path):
                library.write_text(f".lib ff\n\t.LIB {path} TT\nRpair n 0 \\\\\n1k\nRplus n 0\n+ 1k\n.endl ff\n")
                self.assertEqual(verify_base(library, work), CARD_SHA256)
        shadow = work / sibling.name
        shadow.write_text("".join(f".lib {s}\nRprobe n 0 1k\n.endl {s}\n" for s in ("ss", "tt")))
        for directive in (*(f".lib {path} tt" for path in paths), '.include rogue.lib', '\t.INCPSLT rogue.lib',
                          '\t.MODEL\t unexpected NMOS', f'.lib "{spaced}" ss', f'.lib "{shadow}" tt', '.lib tt\n+ ss',
                          '.lib tt\n\n* comment\n\t+ss', '.lib tt\n.title Other\n+ ss', '.lib tt\n.end\n+ ss',
                          '.lib tt\n\\\\\nss', '.lib tt\n\t\\\\  \nss', '.lib tt \\\\\nss'):
            library.write_text(f'.lib ff\n.lib "{sibling}" tt\n{directive}\n.endl ff\n')
            with self.subTest(directive=directive), self.assertRaises(ValueError):
                verify_base(library, work)

    def test_tampered_embedded_library(self):
        library = Path(self.enterContext(tempfile.TemporaryDirectory())) / SHIPPED.name
        text = (ROOT / SHIPPED).read_text()
        mutations = (
            text.replace("delvto=-0.0284", "delvto=+0.500 mulu0=10.0", 1),
            text.replace("M1 d g s b zpdk45_nfet_core ", "M1 d g s b zpdk45_pfet_core ", 1),
            text.replace(".endl ff", ".endl ss", 1),
            text + "\t.MODEL\t nfet_core.1 NMOS (level=54 version=4.8 vth0=0.01)\n",
            text.replace(".lib ff\n", ".lib ff\n.include rogue.lib\n", 1),
        )
        for index, changed in enumerate(mutations):
            library.write_text(changed)
            with self.subTest(mutation=index), self.assertRaises(ValueError):
                verify_base(library)
