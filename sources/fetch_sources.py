# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Re-acquire admitted sources and verify them against their records.

Usage:
    python3 sources/fetch_sources.py DEST_DIR [SOURCE_ID ...]

Selected URL captures in sources/ require a digest. They are downloaded into
DEST_DIR (outside the repository) only after the applicable digest matches:

- "sha256": exact bytes. Some pages (the NCSU FreePDK45 page) embed CMS
  nonces, so their byte hash can change between retrievals.
- "content_sha256": a digest of the page's table text, normalised by
  table_text(). When recorded, this digest decides whether to accept the
  download. Both results are reported if both digests are recorded.

Records identified by a Git commit are not downloaded; check them with git.
Distribution packages inherit their identity from their base-image record and
are reported as skipped.
An unknown source ID stops the command before any download.
Exit status is non-zero if any source ID is unknown, a capture is missing a
digest, or its applicable digest fails.
"""

import hashlib
import json
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
# Limit each blocking socket operation independently of the full download time.
SOCKET_INACTIVITY_SECONDS = 120


class _TableRows:
    def __init__(self, rows, *, implicit):
        self.rows = rows
        self.implicit = implicit
        self.row = self.cell = None

    def start(self, tag):
        if tag == "tr":
            if self.implicit:
                self.finish_row()
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            if self.implicit:
                self._finish_cell()
            self.cell = []
        elif tag in ("thead", "tbody", "tfoot") and self.implicit:
            self.finish_row()

    def end(self, tag):
        if tag in ("td", "th"):
            self._finish_cell()
        elif tag == "tr" or (tag in ("thead", "tbody", "tfoot") and self.implicit):
            self.finish_row()

    def _finish_cell(self):
        if self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None

    def finish_row(self):
        if self.row is not None:
            self._finish_cell()
            if any(self.row):
                self.rows.append(self.row)
            self.row = None


class _TableText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self._flat = _TableRows(self.rows, implicit=False)
        self._table_rows = []
        self._tables = []
        self._table_start = 0

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            if not self._tables:
                self._table_start = len(self.rows)
            else:
                if self._flat is not None:
                    # Preserve legacy bytes for flat tables. Once a table is
                    # nested, use implicit closure for its whole enclosing table.
                    del self.rows[self._table_start:]
                    self._flat = None
                if self._tables[-1].cell is not None:
                    self._tables[-1].cell.append(" ")
            self._tables.append(_TableRows(self._table_rows, implicit=True))
            return
        if self._flat is not None:
            self._flat.start(tag)
        if self._tables:
            self._tables[-1].start(tag)

    def handle_endtag(self, tag):
        if tag == "table" and self._tables:
            self._tables.pop().finish_row()
            if not self._tables:
                if self._flat is None:
                    self.rows.extend(self._table_rows)
                    self._flat = _TableRows(self.rows, implicit=False)
                self._table_rows.clear()
            return
        if self._flat is not None:
            self._flat.end(tag)
        if self._tables:
            self._tables[-1].end(tag)

    def handle_data(self, data):
        if self._flat is not None and self._flat.cell is not None:
            self._flat.cell.append(data)
        if self._tables and self._tables[-1].cell is not None:
            self._tables[-1].cell.append(data)

    def close(self):
        super().close()
        while self._tables:
            self.handle_endtag("table")


def table_text(html):
    """Return the text of every table row, one row per line, cells joined by tabs."""
    parser = _TableText()
    parser.feed(html)
    parser.close()
    return "\n".join("\t".join(row) for row in parser.rows) + "\n"


def content_sha256(html):
    return hashlib.sha256(table_text(html).encode("utf-8")).hexdigest()


def verify(record, data):
    """Return a list of (check, ok) pairs for downloaded bytes."""
    results = []
    if "sha256" in record:
        results.append(("sha256", hashlib.sha256(data).hexdigest() == record["sha256"]))
    if "content_sha256" in record:
        text = data.decode("utf-8", errors="replace")
        results.append(("content_sha256", content_sha256(text) == record["content_sha256"]))
    return results


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    dest = Path(argv[0]).resolve()
    if ROOT in (dest, *dest.parents):
        print("DEST_DIR must be outside the repository")
        return 2
    wanted = set(argv[1:])
    records = [
        json.loads(path.read_text())
        for path in sorted((ROOT / "sources").glob("*.json"))
    ]
    unknown = sorted(wanted.difference(record["id"] for record in records))
    if unknown:
        unknown_ids = ", ".join(repr(source_id) for source_id in unknown)
        print(f"Unknown source IDs: {unknown_ids}", file=sys.stderr)
        return 2

    dest.mkdir(parents=True, exist_ok=True)
    failed = False
    for record in records:
        if wanted and record["id"] not in wanted:
            continue
        if record.get("kind") == "DISTRIBUTION_PACKAGE":
            print(f"{record['id']}: SKIP ({record['package']} inherits identity "
                  f"from {record['origin_record']})")
            continue
        if "url" not in record or "commit" in record:
            continue
        if "sha256" not in record and "content_sha256" not in record:
            failed = True
            print(f"{record['id']}: FAIL (missing sha256 or content_sha256 digest)")
            continue
        request = urllib.request.Request(record["url"], headers={"User-Agent": "zpdk45"})
        started = monotonic()
        try:
            with urllib.request.urlopen(request, timeout=SOCKET_INACTIVITY_SECONDS) as response:
                data = response.read()
        except OSError as error:
            failed = True
            reason = (f"download timed out after {SOCKET_INACTIVITY_SECONDS:g} seconds of socket inactivity"
                      if isinstance(getattr(error, 'reason', error), TimeoutError)
                      else f"download: {error}")
            print(f"{record['id']}: FAIL ({reason}) after {monotonic()-started:.3f} seconds")
            continue
        seconds = monotonic()-started
        results = verify(record, data)
        ok = bool(results) and dict(results).get("content_sha256", all(good for _, good in results))
        if ok:
            suffix = Path(urlsplit(record["url"]).path).suffix
            (dest / (record["id"] + suffix)).write_bytes(data)
        failed |= not ok
        detail = ", ".join(f"{name} {'match' if good else 'MISMATCH'}" for name, good in results)
        detail = detail or "no verification results"
        print(f"{record['id']}: {'OK' if ok else 'FAIL'} ({detail}) after {seconds:.3f} seconds")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
