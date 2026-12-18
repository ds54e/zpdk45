# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Derive the high-threshold (`<CELL>_HVT`) catalog for every cell in FINAL_CELLS.

Each active cell is placed by Euler v2 once. Its HVT CDL is the SVT CDL with
only the model token of each transistor line swapped, and its `vth` marker is
the SVT `vtg` bounds grown by the enclosure rule of tech/hvt.json. The SVT
netlist must describe the transistors of the drawn cell and no others. Utility
cells (tap and fillers) carry no gate, so they must stay transistor-free.
"""
from concurrent.futures import ProcessPoolExecutor
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from checks.common import job_budget
from generators.digital.liberty.config import FINAL_CELLS
from generators.digital.stdcells import euler_v2
from generators.digital.stdcells.generate import FILLERS
from generators.klayout.release import kit_version
from generators.pcells.tapvia import Inputs, ROOT
from tools.strict_io import parse_strict_json

UTILITY = (*FILLERS, 'TAPCELL_X1')
ACTIVE = tuple(name for name in FINAL_CELLS if name not in UTILITY)
SWAP = {'nfet_core': 'nfet_hvt', 'pfet_core': 'pfet_hvt'}
MIN_W_NM, MIN_L_NM = 90, 50
RULE_IDS = {'width': 'PRJ.VTH.1', 'space': 'PRJ.VTH.2', 'enclosure': 'PRJ.VTH.3'}
_NAME = r'[A-Za-z0-9_]+'
_NUMBER = r'(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
_PARAMETERS = {'W': _NUMBER + '[nN]', 'L': _NUMBER + '[nN]', 'AS': _NUMBER, 'AD': _NUMBER, 'PS': _NUMBER,
               'PD': _NUMBER, 'NF': '[1-9][0-9]*', 'M': '1'}


def _hvt_json(root):
    """tech/hvt.json, refusing duplicate keys and non-finite numbers."""
    return parse_strict_json((Path(root) / 'tech/hvt.json').read_bytes(), 'tech/hvt.json')


def hvt_rules(root=ROOT):
    """Read PRJ.VTH.1..3 (nm) and the marker names from tech/hvt.json."""
    data = _hvt_json(root)
    by_id = {rule['id']: rule for rule in data['rules']}
    out, dbu_nm = {}, Inputs(root).dbu_nm
    for key, rule_id in RULE_IDS.items():
        rule = by_id[rule_id]
        value = rule['value']
        # klayout.db wraps a distance past signed 32 bits and int() drops a fraction: either can empty a check.
        # Below 2**30 units a grown or sized cell coordinate stays in range.
        units = Fraction(str(value)) / dbu_nm if type(value) in (int, float) and math.isfinite(value) else 0
        if rule['unit'] != 'nm' or not 0 < units < 2 ** 30 or units.denominator != 1:
            raise ValueError(f'{rule_id}: expected a positive nm value of whole database units, below 2**30 units')
        out[key] = value
    return dict(out, marker=data['markers']['hvt'], svt_marker=data['markers']['svt'])


class CellDefect(ValueError):
    """A built cell failed its netlist audit: a defect of the design, not evidence that could not be gathered."""


def as_defect(check, *args):
    """Run a netlist check; its refusal is a defect of the design."""
    try:
        return check(*args)
    except ValueError as error:
        raise CellDefect(str(error)) from error


def read_cdl(label, subckt, text):
    """(ports, [(fields, {PARAMETER: value})]) of one `.subckt <subckt>` in the CDL form the generators emit.

    Anything else raises. ngspice reads more than blanks as syntax (a comma separates tokens, `;` starts a comment,
    `+` continues a line), so a line is accepted only when every token of it has the emitted form."""
    text = text.replace('\r\n', '\n')
    # ngspice does not end a line where str.splitlines() does at VT, FF, FS, GS, RS, a lone CR, NEL or U+2028, so
    # a device could be a comment to the simulator and a transistor to this audit. NUL and other bytes go too.
    if re.search(r'[^\t\n -~]', text):
        raise ValueError(f'{label}: CDL has a character other than printable ASCII, tab and line end')
    ports, devices, closed = None, [], False
    cell = subckt.removesuffix('_HVT')
    selected = kit_version() if cell in ACTIVE else ()
    patterns = dict(_PARAMETERS, M=_PARAMETERS['NF']) if selected >= (6, 0) else _PARAMETERS
    for line in text.split('\n'):
        fields = line.split()
        if not fields or fields[0] == '*':  # `*#` is not a plain comment to ngspice
            continue
        word, inside = fields[0].lower(), ports is not None and not closed
        if word == '.subckt' and ports is None and fields[1:2] == [subckt] and len(fields) > 2 \
                and all(re.fullmatch(_NAME, p) for p in fields[2:]) \
                and len({p.lower() for p in fields[2:]}) == len(fields[2:]):
            ports = fields[2:]
        elif word == '.ends' and inside and fields[1:] == [subckt]:
            closed = True
        elif word[0] == 'm' and inside and len(fields) == 14 and all(re.fullmatch(_NAME, t) for t in fields[:6]):
            params = {}
            for token in fields[6:]:
                key, _, value = token.partition('=')
                key = key.upper()
                if key not in _PARAMETERS or key in params:
                    raise ValueError(f'{label}: {fields[0]} has a stray or repeated parameter: {token[:40]}')
                if not re.fullmatch(patterns[key], value) or not math.isfinite(float(value.rstrip('nN'))):
                    need = ('a number with the explicit n (nm) suffix' if key in ('W', 'L')
                            else 'a positive integer' if key in ('NF', 'M') and patterns[key] != '1'
                            else '1, as emitted (a parallel copy has no drawn gate)' if key == 'M' else 'a plain number')
                    raise ValueError(f'{label}: {fields[0]} {key}={value[:40]} is not {need}')
                params[key] = value
            devices.append((fields, params))
        else:
            what = 'pin order or subcircuit name' if word in ('.subckt', '.ends') else 'statement'
            raise ValueError(f'{label}: CDL {what} differs from the emitted form: {line.strip()[:60]}')
    if not closed:
        raise ValueError(f'{label}: CDL has no complete .subckt {subckt} ... .ends {subckt} block')
    # ngspice names are case-insensitive and a repeated one aborts the run: `device already exists, bail out`.
    ids = [fields[0].lower() for fields, _ in devices]
    repeated = sorted({i for i in ids if ids.count(i) > 1})
    if repeated:
        raise ValueError(f'{label}: duplicate MOS instance name(s) {", ".join(repeated)}')
    parallel = [(fields[0], int(params['NF']), int(params['M']))
                for fields, params in devices if params['M'] != '1']
    if parallel:
        placed = euler_v2.place(cell)
        centers = euler_v2.audit_geometry(placed.cell, placed.columns)[2]
        groups = {f'M{fingers[0].identity}'.lower(): (nf, len(fingers) // nf)
                  for fingers, nf in euler_v2.cdl_groups(placed.columns, centers, selected)}
        for identity, nf, m in parallel:
            if groups.get(identity.lower()) != (nf, m):
                raise ValueError(f'{label}: {identity} NF={nf} M={m} differs from the drawn Euler chains')
    return ports, devices


def hvt_cdl(name, svt):
    """Swap only the model token of each transistor line and rename the subckt."""
    out = []
    for line in svt.splitlines():
        fields = line.split()
        if _is_device(line):
            if fields[5] not in SWAP:
                raise ValueError(f'{name}: unexpected model {fields[5]}')
            fields[5] = SWAP[fields[5]]
            line = ' '.join(fields)
        elif fields[:2] == ['.subckt', name]:
            line = ' '.join(['.subckt', f'{name}_HVT', *fields[2:]])
        elif fields[:2] == ['.ends', name]:
            line = f'.ends {name}_HVT'
        out.append(line)
    return '\n'.join(out) + '\n'


def _is_device(line):
    """A SPICE MOSFET instance line: first non-blank character m or M, in any case."""
    return line.lstrip()[:1] in ('m', 'M')


def _devices(text):
    """Device fields with the model token lower-cased, so `NFET_CORE` cannot hide."""
    out = []
    for line in text.splitlines():
        if _is_device(line):
            fields = line.split()
            if len(fields) > 5:
                fields[5] = fields[5].lower()
            out.append(fields)
    return out


def audit_pair(name, svt, hvt):
    """Return transistor statistics, or raise when the HVT text is not a pure model swap."""
    read_cdl(name, name, svt)
    read_cdl(name, f'{name}_HVT', hvt)
    a, b = _devices(svt), _devices(hvt)
    if not a or len(a) != len(b):
        raise ValueError(f'{name}: transistor count parity failure ({len(a)} vs {len(b)})')
    if re.search(r'(?i)(?:nfet|pfet)_core', hvt):
        raise ValueError(f'{name}: remaining core transistor in HVT CDL')
    for x, y in zip(a, b, strict=True):
        if x[:5] != y[:5] or x[6:] != y[6:] or SWAP.get(x[5]) != y[5]:
            raise ValueError(f'{name}: HVT line differs beyond the model token: {y[0]}')
        if not re.fullmatch(r'(?:nfet|pfet)_hvt', y[5]):
            raise ValueError(f'{name}: {y[0]} is not an HVT transistor')
        params = {key.upper(): value for key, value in (token.split('=') for token in x[6:])}
        width, length, fingers = float(params['W'][:-1]), float(params['L'][:-1]), int(params['NF'])
        if width / fingers < MIN_W_NM or length < MIN_L_NM:
            raise ValueError(f'{name}: {x[0]} below minimum W {MIN_W_NM} nm or L {MIN_L_NM} nm')
    head = lambda text: [f for f in map(str.split, text.splitlines()) if f and f[0].lower() == '.subckt']
    if len(head(svt)) != 1 or len(head(hvt)) != 1 or head(svt)[0][2:] != head(hvt)[0][2:] \
            or head(hvt)[0][1] != f'{name}_HVT':
        raise ValueError(f'{name}: pin order or subcircuit name changed')
    # Every statement of the HVT text must equal the SVT statement, bar the subckt name and model token.
    s_lines, h_lines = svt.splitlines(), hvt.splitlines()
    if len(s_lines) != len(h_lines):
        raise ValueError(f'{name}: HVT CDL has {len(h_lines)} lines, the SVT CDL {len(s_lines)}')
    for s_line, h_line in zip(s_lines, h_lines, strict=True):
        want = s_line.split()
        if _is_device(s_line):
            want[5] = SWAP.get(want[5], want[5])
        elif want[:2] in (['.subckt', name], ['.ends', name]):
            want[1] = f'{name}_HVT'
        if want != h_line.split():
            raise ValueError(f'{name}: HVT CDL line differs from the SVT CDL beyond the model token '
                             f'and subcircuit name: {h_line.strip()[:60]}')
    return dict(transistors=len(b), nfets=sum(d[5] == 'nfet_hvt' for d in b),
                pfets=sum(d[5] == 'pfet_hvt' for d in b), fingers=expected_fingers(svt))


def expected_fingers(cdl):
    """Count the physical gate fingers represented by the CDL."""
    total = 0
    physical = kit_version() >= (6, 0)
    for fields in _devices(cdl):
        params = dict(token.upper().split('=', 1) for token in fields[6:] if '=' in token)
        if not re.fullmatch(r'[1-9][0-9]*', params.get('NF', '')):
            raise ValueError(f'{fields[0]}: NF= must be a positive integer')
        total += int(params['NF']) * (int(params['M']) if physical else 1)
    return total


def excluded_layers(root=ROOT):
    """Drawing (layer, datatype) pairs that may not touch a gate (PRJ.VT.1 `excluded_layers`), by name."""
    data = _hvt_json(root)
    names = next(r['excluded_layers'] for r in data['rules'] if r['id'] == 'PRJ.VT.1')
    inputs = Inputs(root)
    return {n: (inputs.layers[n]['gds_layer'], inputs.layers[n]['purposes']['drawing']) for n in names}


def hvt_rectangles(cell, rules, root=ROOT):
    """Return (rectangles, vth marker bounds): vtg removed, vth grown by PRJ.VTH.3."""
    inputs = Inputs(root)
    layer = {key: (inputs.layers[key]['gds_layer'], inputs.layers[key]['purposes']['drawing'])
             for key in ('active', 'poly', 'vtg', rules['marker'])}
    layer.update(excluded_layers(root))
    grow = int(rules['enclosure'] / inputs.dbu_nm)
    marker = tuple((r.x1 - grow, r.y1 - grow, r.x2 + grow, r.y2 + grow)
                   for r in cell.rectangles if (r.layer, r.datatype) == layer['vtg'])
    kept = tuple((r.layer, r.datatype, r.x1, r.y1, r.x2, r.y2) for r in cell.rectangles
                 if (r.layer, r.datatype) != layer['vtg'])
    return kept, marker, layer, inputs.dbu_nm


def marker_violations(kept, marker, layer, rules, dbu_nm, vtg=(), expected_gates=None, excluded=()):
    """Count PRJ.VTH.1..3 violations with klayout.db regions (all in dbu).

    `kept` rectangles are (layer, datatype, x1, y1, x2, y2) and `layer` maps a name to its exact
    (layer, datatype) drawing pair, so shapes on another datatype (for example 7/1) never count.

    `coverage` counts gate area outside vth; `vtg_on_gate` counts gate area that
    still carries an SVT marker (PRJ.VT.1 whole-gate single marker). The SVT marker is the union of
    `vtg` and any vtg rectangle still present in `kept`. The HVT marker is the union of `marker` and
    any `vth` rectangle still present in `kept`, so pre-existing HVT shapes are checked too.
    With `expected_gates` (the CDL finger count, 0 for a MOS-free cell) `gate_count` is the difference between
    that and the number of drawn poly(9/0) x active(7/0) gate polygons, so a stripped, re-typed or partly
    missing gate cannot leave the marker checks vacuously empty; `excluded_gate` is the gate area that
    overlaps any `excluded` layer name (thick oxide, PRJ.VT.1).
    PRJ.VTH.2 also counts every overlap or touch between vth and vtg, wherever it is.
    As in generators/klayout/generate.py, same-layer spacing is `isolated` (a notch inside one polygon is
    legal) and PRJ.VTH.3 is the enlarged-gate difference `gate.sized(enclosure) - vth`.
    """
    import klayout.db as db

    def region(boxes):
        out = db.Region()
        for x1, y1, x2, y2 in boxes:
            out.insert(db.Box(x1, y1, x2, y2))
        return out.merged()

    def of(name):
        return region(r[2:] for r in kept if r[:2] == layer[name])

    gate = of('poly') & of('active')
    vth = region([*marker, *(r[2:] for r in kept if r[:2] == layer[rules['marker']])])
    svt = region([*vtg, *(r[2:] for r in kept if r[:2] == layer['vtg'])])
    dbu = lambda nm: int(nm / dbu_nm)
    out = {}
    if expected_gates is not None:
        out = {'gate_count': abs(gate.count() - expected_gates),
               'excluded_gate': sum((gate & of(name)).count() for name in excluded)}
    return {**out, 'PRJ.VTH.1': vth.width_check(dbu(rules['width'])).count(),
            'PRJ.VTH.2': (vth.isolated_check(dbu(rules['space'])).count()
                          + vth.separation_check(svt, dbu(rules['space'])).count()
                          + vth.interacting(svt).count()),
            'PRJ.VTH.3': (gate.sized(dbu(rules['enclosure'])) - vth).count(),
            'coverage': (gate - vth).count(), 'vtg_on_gate': (gate & svt).count()}


def layout_problems(name, svt, placed):
    """Where the SVT netlist, the placement and the drawn cell disagree (empty when they agree). The expected ports,
    nodes, models, sizes, fingers and junctions come from the placed transistors, never from the netlist writer."""
    problems, centers = [], placed.centers
    try:
        centers = euler_v2.audit_geometry(placed.cell, placed.columns)[2]
    except ValueError as error:
        problems.append(f'{name}: drawn layout audit failed ({error})')
    ports, devices = read_cdl(name, name, svt)
    if ports != list(euler_v2.source_cell(name).ports):
        problems.append(f'{name}: netlist pin order differs from the cell')
    junctions = {identity: values for identity, *values in euler_v2.junctions_for(placed.columns, centers)}
    want = {}
    for fingers, nf in euler_v2.cdl_groups(placed.columns, centers):
        identity, model, drain, gate, source, body, width, length = fingers[0].device()
        m = len(fingers) // nf
        areas = zip(('AS', 'AD', 'PS', 'PD'), euler_v2.aligned_junctions(fingers, junctions, m), strict=True)
        want[f'M{identity}'] = ([drain, gate, source, body, model],
                                dict(areas, W=width * nf, L=length, NF=nf, M=m))
    have = {fields[0]: (fields[1:6], {key: Decimal(value.rstrip('nN')) for key, value in params.items()})
            for fields, params in devices}
    wrong = sorted(key for key in want.keys() | have.keys() if want.get(key) != have.get(key))
    if wrong:
        problems.append(f'{name}: netlist differs from the placed layout at {", ".join(wrong[:3])}')
    return problems


def build_entry(name):
    """Build and audit one cell. Pure data in, pure data out, so it can run in a child process."""
    rules = hvt_rules()
    excluded = tuple(excluded_layers())
    if name in UTILITY:
        cell = euler_v2.utility_cell(name)
        if cell.devices:
            raise ValueError(f'{name}: utility cell has transistors')
        kept, _, layer, dbu_nm = hvt_rectangles(cell, rules)
        violations = marker_violations(kept, (), layer, rules, dbu_nm, expected_gates=0, excluded=excluded)
        return dict(name=name, kind='utility', transistors=0, violations=violations, hvt_cdl=None)
    placed = euler_v2.place(name)
    svt = euler_v2.cdl_text(name, placed.columns, placed.centers)
    as_defect(read_cdl, name, name, svt)  # before the swap, which reads fields by position
    hvt = hvt_cdl(name, svt)
    stats = as_defect(audit_pair, name, svt, hvt)
    kept, marker, layer, dbu_nm = hvt_rectangles(placed.cell, rules)
    if not marker:
        raise ValueError(f'{name}: no gate marker region')
    if not stats['fingers']:
        raise ValueError(f'{name}: no gate finger in the CDL')
    violations = marker_violations(kept, marker, layer, rules, dbu_nm, expected_gates=stats['fingers'],
                                   excluded=excluded)
    inset = min(min(x1, placed.cell.width - x2) for x1, _, x2, _ in marker) * float(dbu_nm)
    return dict(name=name, kind='active', violations=violations, hvt_cdl=hvt, markers=len(marker),
                layout_problems=as_defect(layout_problems, name, svt, placed),
                marker_bounds=marker, edge_inset_nm=inset, sha256=sha256(hvt.encode()).hexdigest(), **stats)


def build_catalog(names=FINAL_CELLS, jobs=1):
    """Return {cell: entry} for names, each cell in FINAL_CELLS, using at most `jobs` processes."""
    names = tuple(names)
    if not names or len(set(names)) != len(names) or not set(names) <= set(FINAL_CELLS):
        raise ValueError('Empty, duplicate or unknown cell selection')
    jobs = max(1, min(int(jobs), len(names), job_budget()))
    if jobs == 1:
        entries = [build_entry(name) for name in names]
    else:
        with ProcessPoolExecutor(jobs) as pool:
            entries = list(pool.map(build_entry, names))
    return {entry['name']: entry for entry in entries}


def write_catalog(catalog, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    for name, entry in catalog.items():
        if entry['hvt_cdl']:
            (out / f'{name}_HVT.cdl').write_text(entry['hvt_cdl'])
    manifest = {name: {k: v for k, v in entry.items() if k != 'hvt_cdl'} for name, entry in catalog.items()}
    (out / 'hvt-catalog.json').write_text(json.dumps(manifest, indent=1, sort_keys=True) + '\n')
