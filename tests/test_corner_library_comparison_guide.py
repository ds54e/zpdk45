# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Replay the corner library comparison recipe with a recording generator."""

import os
from pathlib import Path
import tempfile
import unittest

from checks.guide.pages import SHELL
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
