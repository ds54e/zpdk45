# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Reference bias tolerances, finite-data checks and project response bounds."""
import math
import re

HEADER = ['v-sweep', 'vg_out', 'vd_out', 'id_out', 'is_out', 'ig_out']
# Project numerical comparison tolerances, unchanged from the reference.
REL_TOL, ABS_TOL = 1e-8, 1e-10
ERROR = re.compile(r'\berror\b|\bfatal\b|unknown\s+(?:model|subckt|parameter)|'
                   r'unknown\s+param|unrecogni[sz]ed\s+param|invalid\s+param|'
                   r'no\s+such\s+vector|simulation\s+interrupted|timestep\s+too\s+small|'
                   r"can(?:not|'t)\s+find.*model|could\s+not\s+find.*model|"
                   r'redefinition of .subckt|aborted', re.I)
UNKNOWN = re.compile(
    r"(?m)^\s*(?:(?:warning|error|fatal)(?:\s+error)?\s*[:,]?\s*)?"
    r"(?:unknown\s+(?:model|subckt)\b|can(?:not|'t)\s+find\b[^\n]*\bmodel\b|"
    r"could\s+not\s+find\b[^\n]*\bmodel(?:name)?\b|"
    r"model\b[^\n]*\bnot\s+found\b|"
    r"no\s+(?:valid\s+|matching\s+)?model(?:name)?\s+(?:available|found|for|named)\b|"
    r"(?:no|missing)\s+(?:valid\s+|matching\s+)?bin\b)", re.I)


def close(a, b):
    return math.isclose(a, b, rel_tol=REL_TOL, abs_tol=ABS_TOL)


def parse_sweep(text, spec, passive=False):
    rows = [line.split() for line in text.splitlines() if line.strip()]
    header = [spec['axis'], 'value_out'] if passive else HEADER
    if not rows or [v.lower() for v in rows[0]] != header:
        raise ValueError('waveform_header')
    if len(rows)-1 != spec['points'] or spec['points'] != 101:
        raise ValueError('point_count')
    start, stop, step = spec['grid_v']
    if not all(math.isfinite(v) for v in (start, stop, step)) or not math.isclose(start+100*step, stop, abs_tol=ABS_TOL):
        raise ValueError('invalid_expected_grid')
    result = []
    for index, words in enumerate(rows[1:]):
        row = [float(v) for v in words]
        if len(row) != len(header):
            raise ValueError('waveform_columns')
        if not all(math.isfinite(v) for v in row):
            raise ValueError('nonfinite')
        axis = start + index*step
        if not close(row[0], axis):
            raise ValueError('bias_grid')
        if not passive:
            if spec['axis'] not in ('VG', 'VD'):
                raise ValueError('invalid_axis')
            if not close(row[1 if spec['axis']=='VG' else 2], axis) or not close(row[2 if spec['axis']=='VG' else 1], spec['fixed_v']):
                raise ValueError('bias_grid')
        if any(v < 0 for v in row[1 if passive else 3:]):
            raise ValueError('negative_magnitude')
        result.append(row)
    # Passive benches additionally require a nonzero response; no fitted target.
    if passive and result[-1][1] <= 0:
        raise ValueError('zero_response')
    return result


def assess(code, output, texts, meta):
    reasons = []
    if code != 0:
        reasons.append('exit_status')
    diagnostics = '\n'.join(line for line in output.splitlines()
                            if not line.lstrip().startswith('*') and not line.lower().startswith('circuit:'))
    if ERROR.search(diagnostics) or UNKNOWN.search(diagnostics):
        reasons.append('simulator_diagnostic')
    passive = meta.get('flavor') == 'passive'
    if len(texts) != len(meta['sweeps']) or len(texts) != (4 if meta['bench']=='id_vds_family' else 1):
        reasons.append('sweep_count')
    sweeps = []
    for text, spec in zip(texts, meta['sweeps']):
        try:
            sweeps.append(parse_sweep(text, spec, passive))
        except ValueError as exc:
            reasons.append(str(exc))
    if not reasons:
        bound = meta['response_bound']
        value = sweeps[bound['sweep']][-1][bound['column']]
        if not bound['minimum'] <= value <= bound['maximum']:
            reasons.append('response_bound')
    return reasons
