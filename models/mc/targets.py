# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Fail-closed loader for the twelve owner-approved mismatch rows only."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LENGTHS = (50, 120, 400)
PIN = {'N': (3.2, 5.6, 4.5, 7.4, 5.7, 9.5),
       'P': (3.2, 5.3, 3.4, 6.3, 3.9, 6.0)}


def validate(rows):
    """Accept selected M rows, never use any other target as calibration."""
    ids = [f'{p}-M-{i:02}' for p in PIN for i in range(3, 9)]
    if any(re.fullmatch(r'[NP]-M-0[12]', r.get('id', '')) for r in rows):
        raise ValueError('retired_id')
    actual = [r.get('id') for r in rows]
    if len(actual) != len(set(actual)):
        raise ValueError('duplicate_id')
    if set(actual) != set(ids):
        raise ValueError('missing_or_extra_id')
    result = {p.lower(): {} for p in PIN}
    for r in rows:
        p, _, number = r['id'].split('-')
        i = int(number)-3
        length = LENGTHS[i//2]
        beta = i % 2
        if r.get('unit') != ('%·µm' if beta else 'mV·µm'):
            raise ValueError('unit')
        if r.get('class') != 'PEER_REVIEWED' or r.get('stage') != 'B4':
            raise ValueError('class')
        if r.get('quantity') != ('A_β' if beta else 'A_VT'):
            raise ValueError('quantity')
        if re.findall(r'drawn L = ([0-9]+) nm', r.get('condition', '')) != [str(length)]:
            raise ValueError('evaluation_length')
        if r.get('tolerance') != {'text': '± 20 %', 'kind': 'rel', 'amount': 20, 'unit': '%'}:
            raise ValueError('tolerance')
        if r.get('value') != {'text': str(PIN[p][i]), 'centre': PIN[p][i]}:
            raise ValueError('pinned_coefficient')
        if r.get('source_ids') != ['hart-2020-cryo-mismatch']:
            raise ValueError('source')
        result[p.lower()].setdefault(length, {})['beta' if beta else 'vt'] = PIN[p][i]
    return result


def load(root=ROOT):
    rows = []
    for name in ('nmos', 'pmos'):
        data = json.loads((Path(root)/f'models/targets/{name}.json').read_text())
        # Only M objects are observed; other rows are never returned or logged.
        rows.extend(r for r in data if re.fullmatch(r'[NP]-M-[0-9]+', r.get('id', '')))
    return validate(rows)
