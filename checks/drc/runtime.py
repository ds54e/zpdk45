# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the generated DRC deck with the pinned local application."""
import importlib.metadata
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
from generators.klayout.manifest import check_python, check_version, validate_manifest, executable
from checks.common import write_json


def identities():
    data = validate_manifest()
    check_python(data)
    check_version(importlib.metadata.version('klayout'), data['tools']['klayout']['version'])
    return data


def invoke(deck, layout, report, route=None, *, selected_layout=None):
    data = identities()
    app = route or executable('klayout')
    deck, layout, report = (Path(p).resolve() for p in (deck, layout, report))
    report.parent.mkdir(parents=True, exist_ok=True)
    report.unlink(missing_ok=True)
    version = subprocess.run([app, '-b', '-v'], capture_output=True, text=True, check=True,
                             env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
    match = re.fullmatch(r'KLayout\s+(\S+)\s*', version.stdout)
    if not match:
        raise ValueError('Unrecognized KLayout version')
    check_version(match[1], data['tools']['klayout']['version'])
    start = time.monotonic()
    selection = ['-rd', f'selected_layout={selected_layout.resolve()}'] if selected_layout is not None else []
    result = subprocess.run([app, '-b', '-r', str(deck), '-rd', f'input={layout}', '-rd', f'report={report}', *selection],
                            capture_output=True, text=True, env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'})
    report.with_suffix('.log').write_text(result.stdout+'\n'+result.stderr)
    if result.returncode or not report.is_file():
        raise RuntimeError('DRC application failed; see build logs')
    from tools.zpdk45_drc import report_counts, report_complete
    from generators.klayout.generate import load_tech
    doc = load_tech()
    report_counts(report, doc)
    report_complete(report, deck, doc)
    return dict(report_written=True, seconds=time.monotonic()-start, version=match[1])


def items(path):
    import klayout.rdb as rdb
    report = rdb.ReportDatabase('ZPDK45 results')
    report.load(str(path))
    return [{'rule': report.category_by_id(i.category_id()).name(),
             'cell': report.cell_by_id(i.cell_id()).name(),
             'values': [v.to_s() for v in i.each_value()]} for i in report.each_item()]
