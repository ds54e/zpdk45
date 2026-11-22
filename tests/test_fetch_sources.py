# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline checks of the source re-acquisition helper."""

import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sources"))

import fetch_sources  # noqa: E402

PAGE = """<html><body><p>nonce 123</p><table>
<tr><th>Layer</th><th>Thickness  (nm)</th></tr>
<tr><td>Metal&nbsp;1</td><td> 130 </td></tr>
<tr><td></td><td></td></tr>
</table></body></html>"""


class FetchSourcesTest(unittest.TestCase):
    def test_table_text_normalises_cells(self):
        self.assertEqual(fetch_sources.table_text(PAGE),
                         "Layer\tThickness (nm)\nMetal 1\t130\n")

    def test_content_digest_ignores_text_outside_tables(self):
        other = PAGE.replace("nonce 123", "nonce 456")
        self.assertEqual(fetch_sources.content_sha256(PAGE),
                         fetch_sources.content_sha256(other))

    def test_content_digest_detects_table_change(self):
        changed = PAGE.replace("130", "131")
        self.assertNotEqual(fetch_sources.content_sha256(PAGE),
                            fetch_sources.content_sha256(changed))

    def test_verify_reports_each_check(self):
        data = PAGE.encode()
        record = {"sha256": hashlib.sha256(data).hexdigest(),
                  "content_sha256": fetch_sources.content_sha256(PAGE)}
        self.assertEqual(fetch_sources.verify(record, data),
                         [("sha256", True), ("content_sha256", True)])

    def test_html_records_carry_a_content_digest(self):
        for path in (ROOT / "sources").glob("*.json"):
            record = json.loads(path.read_text())
            if record.get("url", "").endswith("/"):
                self.assertRegex(record.get("content_sha256", ""), r"^[0-9a-f]{64}$", path.name)
