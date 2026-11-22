# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Re-acquire admitted sources and verify them against their records.

Usage:
    python3 sources/fetch_sources.py DEST_DIR [SOURCE_ID ...]

For each record in sources/ that has a "url", the file is downloaded into
DEST_DIR (under build/) and checked:

- "sha256": exact bytes. Some pages (the NCSU FreePDK45 page) embed CMS
  nonces, so their byte hash changes between retrievals.
- "content_sha256": a digest of the page's table text, normalised by
  table_text(). This is the check that matters for HTML pages.

Records identified by a Git commit are not downloaded; check them with git.
Exit status is non-zero if any check fails.
"""

import hashlib
import json
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _TableText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self._row, self._cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._cell is not None:
                self._row.append(" ".join("".join(self._cell).split()))
                self._cell = None
            if any(self._row):
                self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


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
    dest.mkdir(parents=True, exist_ok=True)
    failed = False
    for path in sorted((ROOT / "sources").glob("*.json")):
        record = json.loads(path.read_text())
        if wanted and record["id"] not in wanted or "url" not in record or "commit" in record:
            continue
        request = urllib.request.Request(record["url"], headers={"User-Agent": "zpdk45"})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                data = response.read()
        except OSError as error:
            failed = True
            print(f"{record['id']}: FAIL (download: {error})")
            continue
        (dest / (record["id"] + Path(record["url"]).suffix)).write_bytes(data)
        results = verify(record, data)
        # Content digest decides for volatile pages; otherwise all checks must pass.
        ok = dict(results).get("content_sha256", all(ok for _, ok in results))
        failed |= not ok
        detail = ", ".join(f"{name} {'match' if good else 'MISMATCH'}" for name, good in results)
        print(f"{record['id']}: {'OK' if ok else 'FAIL'} ({detail})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
