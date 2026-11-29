# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Offline checks of the source re-acquisition helper."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
import select
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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


class SourceSelectionTest(unittest.TestCase):
    CAPTURE = b"Project-authored sample capture\n"
    URL = "https://example.invalid/sample.txt"
    PACKAGE_ID = "python-3.12-distribution"

    def setUp(self):
        scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = scratch / "repository"
        self.records = root / "sources"
        self.records.mkdir(parents=True)
        (self.records / "capture.json").write_text(json.dumps({
            "id": "sample",
            "url": self.URL,
            "sha256": hashlib.sha256(self.CAPTURE).hexdigest(),
        }))
        (self.records / "revision.json").write_text(json.dumps({
            "id": "sample-revision",
            "url": "https://example.invalid/sample-revision.git",
            "commit": "a" * 40,
        }))
        self.dest = scratch / "captures"
        self.capture_path = self.dest / "sample.txt"
        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.enterContext(patch.object(fetch_sources, "ROOT", root))
        self.urlopen = self.enterContext(patch.object(
            fetch_sources.urllib.request, "urlopen",
            side_effect=lambda *args, **kwargs: io.BytesIO(self.CAPTURE),
        ))

    def run_fetch(self, *source_ids):
        with redirect_stdout(self.stdout), redirect_stderr(self.stderr):
            return fetch_sources.main([str(self.dest), *source_ids])

    def add_package_record(self):
        filename = self.PACKAGE_ID + ".json"
        (self.records / filename).write_bytes((ROOT / "sources" / filename).read_bytes())

    def assert_capture_fetched(self):
        self.urlopen.assert_called_once()
        self.assertEqual(self.urlopen.call_args.args[0].full_url, self.URL)
        self.assertEqual(self.urlopen.call_args.kwargs, {"timeout": 120})
        self.assertEqual(list(self.dest.iterdir()), [self.capture_path])
        self.assertEqual(self.capture_path.read_bytes(), self.CAPTURE)
        self.assertIn("sample: OK (sha256 match)", self.stdout.getvalue())

    def test_unknown_id_does_not_create_destination(self):
        status = self.run_fetch("sampl")
        self.urlopen.assert_not_called()
        self.assertFalse(self.dest.exists())
        self.assertNotEqual(status, 0)
        self.assertIn("'sampl'", self.stderr.getvalue())

    def test_mixed_selection_leaves_existing_capture_untouched(self):
        self.dest.mkdir()
        original = b"Existing capture\n"
        self.capture_path.write_bytes(original)
        status = self.run_fetch("sample", "sampl", "sampel")
        self.urlopen.assert_not_called()
        self.assertEqual(list(self.dest.iterdir()), [self.capture_path])
        self.assertEqual(self.capture_path.read_bytes(), original)
        self.assertNotEqual(status, 0)
        self.assertIn("'sampel', 'sampl'", self.stderr.getvalue())

    def test_valid_capture_id_fetches_capture(self):
        self.assertEqual(self.run_fetch("sample"), 0)
        self.assert_capture_fetched()

    def test_repeated_capture_id_fetches_once(self):
        self.assertEqual(self.run_fetch("sample", "sample"), 0)
        self.assert_capture_fetched()

    def test_no_source_ids_fetches_only_digest_backed_capture(self):
        self.add_package_record()
        self.assertEqual(self.run_fetch(), 0)
        self.assert_capture_fetched()

    def test_commit_id_succeeds_without_fetching(self):
        self.assertEqual(self.run_fetch("sample-revision"), 0)
        self.urlopen.assert_not_called()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_distribution_package_id_succeeds_without_fetching(self):
        self.add_package_record()
        self.assertEqual(self.run_fetch(self.PACKAGE_ID), 0)
        self.assertIn(f"{self.PACKAGE_ID}: SKIP (python3.12", self.stdout.getvalue())
        self.assertIn("sources/almalinux-9-container.json", self.stdout.getvalue())
        self.urlopen.assert_not_called()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_capture_without_digest_fails_before_fetching(self):
        record_path = self.records / "capture.json"
        record = json.loads(record_path.read_text())
        del record["sha256"]
        record_path.write_text(json.dumps(record))
        self.dest.mkdir()
        original = b"Existing capture\n"
        self.capture_path.write_bytes(original)
        self.assertEqual(self.run_fetch("sample"), 1)
        self.assertIn("sample: FAIL", self.stdout.getvalue())
        self.urlopen.assert_not_called()
        self.assertEqual(list(self.dest.iterdir()), [self.capture_path])
        self.assertEqual(self.capture_path.read_bytes(), original)

    def test_inactive_capture_socket_cannot_publish(self):
        self.assertEqual(fetch_sources.SOCKET_INACTIVITY_SECONDS, 120)

        @contextmanager
        def open_local(request, *, timeout):
            self.assertEqual(timeout, .05)

            def read():
                client.read(8)
                if not select.select([client], [], [], timeout)[0]:
                    raise TimeoutError("no more response bytes")
                self.fail("The fixture unexpectedly supplied more response bytes")

            yield SimpleNamespace(read=read)

        self.dest.mkdir()
        original = b"Existing capture\n"
        self.capture_path.write_bytes(original)
        # The response stub delivers a prefix over a pipe and holds its writer open.
        read_fd, write_fd = os.pipe()
        with (os.fdopen(read_fd, "rb") as client, os.fdopen(write_fd, "wb") as server,
              patch.object(fetch_sources, "SOCKET_INACTIVITY_SECONDS", .05)):
            self.urlopen.side_effect = open_local
            server.write(self.CAPTURE[:8])
            server.flush()
            self.assertEqual(self.run_fetch("sample"), 1)
        self.assertIn("sample: FAIL (download timed out after 0.05 seconds of socket inactivity)",
                      self.stdout.getvalue())
        self.assertNotIn("sample: OK", self.stdout.getvalue())
        self.assertEqual(self.capture_path.read_bytes(), original)
