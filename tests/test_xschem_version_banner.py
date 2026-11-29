# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise Xschem version banners through the tool checker."""

import sys

from tests.test_env import ToolPrefixTest, executable


class XschemVersionBannerTests(ToolPrefixTest):
    def setUp(self):
        super().setUp()
        self.prefix = self.fake_prefix()
        self.version = next(pin["version"] for pin in self.data["inputs"]
                            if pin["name"] == "xschem")
        self.banner = f"XSCHEM V{self.version}"

    def probe(self, stdout, stderr):
        executable(self.prefix / "bin" / "xschem", "import sys\n"
                   f"sys.stdout.write({stdout!r})\nsys.stderr.write({stderr!r})\n")
        return self.invoke([sys.executable, self.env / "check_tools.py", "--prefix", self.prefix])

    def test_pinned_banner_on_stderr_with_unrelated_stdout(self):
        for notice in ("Startup notice\n", "Startup notice", "XSCHEM VHDL netlisting enabled\n"):
            with self.subTest(notice=notice):
                result = self.probe(notice, self.banner + "\n")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"xschem: {self.version} (expected {self.version}) OK", result.stdout)

    def test_complete_version_token_is_compared(self):
        for suffix in (".1", "-rc1"):
            with self.subTest(suffix=suffix):
                result = self.probe("Startup notice\n", self.banner + suffix + "\n")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"xschem: {self.version}{suffix} (expected {self.version}) FAIL",
                              result.stdout)

    def test_conflicting_banner_after_pinned_banner_is_ambiguous(self):
        conflicting = self.banner + "-rc1\n"
        for stdout, stderr in (("", self.banner + "\n" + conflicting),
                               (self.banner, conflicting)):
            with self.subTest(stdout=stdout, stderr=stderr):
                result = self.probe(stdout, stderr)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("xschem: FAIL: no unambiguous version in output:", result.stdout)
