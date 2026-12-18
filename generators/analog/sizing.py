# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Size a five-transistor OTA from 5D gm/Id tables and confirm it by ngspice OP and AC."""
from functools import lru_cache
from itertools import product
from pathlib import Path
import math, numpy as np, re

from tools.strict_io import parse_strict_json
from examples.analog.bundle_sizing.replay import TARGETS, judge, simulate
from models.fit.gm_id_lut import LIBRARY, SealedCard, identity, qualification_limit, unsupported

REQUIRED, OPTIONAL = ('vdd', 'vicm', 'cload_f', *TARGETS), ('nfet', 'pfet')
GM_ID = {'pair': (18, 14, 10), 'load': (12, 8), 'tail': (14, 10)}  # Project values, in 1/V.
GBW_MARGIN, LEVER_STEP, REPLAYS = 1.15, 0.2, 4
DEVICES, GRID_NM = Path(__file__).resolve().parents[2] / 'devices', 5  # contracts in nm; the drawing grid in nm


@lru_cache(maxsize=None)
def _limits(model):
    """The (min, max) of W and L in nm from the device contract, following interface_from for HVT cards."""
    if not re.fullmatch(r'[np]fet_(core|hvt)', model):
        raise ValueError(f'unsupported model {model!r}')
    path = next(DEVICES.glob(f'**/{model}.json'))
    card = parse_strict_json(path.read_bytes(), model)
    return _limits(card['interface_from']) if 'interface_from' in card else \
        {key: (card['parameters'][key]['min'], card['parameters'][key]['max']) for key in 'WL'}


class _Refused(Exception):
    """A candidate left the tables or the headroom; the argument is the limit_id."""


def _get(table, quantity, *point):
    if (found := table.query(quantity, *point))['status'] != 'OK':
        raise _Refused(found['limit_id'])
    return found['value']


def _solve(table, l, current, target, bias, span, above='ANA-LUT-BOUNDS'):
    """Find Vgs for gm/Id = target and the width for the current; bias(vgs) = (Vds, Vbs); above: Vgs past span."""
    snap = lambda x: round(x / 5e-9) * 5e-9  # Every width is on the 5 nm drawing grid before it is queried.
    w = snap(np.sqrt(table.axes[0][0] * table.axes[0][-1]))
    for _ in range(3):
        previous = vgs = None
        for v in np.arange(span[0], span[1] + 1e-9, 0.025):
            found = table.query('gm_id', w, l, float(v), *bias(float(v)))
            if found['status'] != 'OK':
                previous = None
                continue
            error = found['value'] - target
            if previous and previous[1] >= 0 > error:
                vgs = float(previous[0] + (v - previous[0]) * previous[1] / (previous[1] - error))
                break
            previous = (float(v), error)
        if vgs is None:
            raise _Refused(above if previous and previous[1] >= 0 else 'ANA-LUT-BOUNDS')
        w = snap(current / _get(table, 'id_w', w, l, vgs, *bias(vgs)))  # The query refuses a width off the table.
    point = (w, l, vgs, *bias(vgs))
    return {'model': table.family, 'w': w, 'l': l, 'id_a': current, 'gm_id': target, 'vgs_v': vgs, 'vds_v': point[3],
            'vbs_v': point[4], 'vov_v': vgs - _get(table, 'vth', *point), 'vdsat_v': _get(table, 'vdsat', *point),
            'gds_s': target * current / _get(table, 'gm_gds', *point), 'cgg_f': _get(table, 'cgg_w', *point) * w}


def _candidate(spec, n, p, lengths, targets):
    vdd, vicm = spec['vdd'], spec['vicm']
    current = (gm := 2 * math.pi * spec['gbw_hz_min'] * GBW_MARGIN * spec['cload_f']) / targets['pair']
    load = _solve(p, lengths['load'], current, targets['load'], lambda v: (v, 0.0), (0.2, min(vdd, p.axes[2][-1])))
    vout = vdd - load['vgs_v']
    pair = _solve(n, lengths['pair'], current, targets['pair'], lambda v: (vout - vicm + v, v - vicm),
                  (0.2, min(vicm, n.axes[2][-1])), 'ANA-HEADROOM' if vicm < n.axes[2][-1] else 'ANA-LUT-BOUNDS')
    vtail = vicm - pair['vgs_v']
    if vtail <= 0 or pair['vds_v'] <= 0:
        raise _Refused('ANA-HEADROOM')
    tail = _solve(n, lengths['tail'], 2 * current, targets['tail'], lambda v: (vtail, 0.0), (0.2, min(vdd, n.axes[2][-1])))
    here = (tail['w'], tail['l'], tail['vgs_v'])  # Diode at Vds = Vgs, tail at Vtail: correct the current.
    ibias = 2 * current * _get(n, 'id_w', *here, tail['vgs_v'], 0.0) / _get(n, 'id_w', *here, vtail, 0.0)
    headroom = min(pair['vds_v'] - pair['vdsat_v'], load['vgs_v'] - load['vdsat_v'], vtail - tail['vdsat_v'])
    if headroom < spec['headroom_v_min']:
        raise _Refused('ANA-HEADROOM')
    gbw = gm / (2 * math.pi * spec['cload_f'])
    pole = targets['load'] * current / (2 * math.pi * 2 * load['cgg_f'])
    predicted = {'gain_db': 20 * math.log10(gm / (pair['gds_s'] + load['gds_s'])), 'gbw_hz': gbw,
                 'pm_deg': 90 - math.degrees(math.atan(gbw / pole) - math.atan(gbw / pole / 2)),
                 'headroom_v': headroom, 'i_tail_a': 2 * current, 'vout_v': vout, 'vtail_v': vtail}
    devices = {'pair': pair, 'load': load, 'tail': tail}
    circuit = {'vdd': vdd, 'vicm': vicm, 'cload_f': spec['cload_f'], 'ibias_a': ibias,
               **{role: {key: part[key] for key in ('model', 'w', 'l')} for role, part in devices.items()}}
    return {'circuit': circuit, 'devices': devices, 'predicted': predicted}


def measure_levers(circuit, base, corner, library):
    """Raise each knob 20 % (back 20 % at the upper bound); sensitivity is per unit fractional increase."""
    knobs, levers = {f'{key.upper()}_{role}': (role, key) for key in 'wl' for role in ('pair', 'load', 'tail')}, {}
    for name, (role, key) in {**knobs, 'I_tail': (None, 'ibias_a')}.items():
        changed = {k: dict(v) if isinstance(v, dict) else v for k, v in circuit.items()}
        target, old = (changed[role] if role else changed), (circuit[role] if role else circuit)[key]
        if role:  # Snap to the grid inside this dimension's contract bounds; step back when the snapped +20 % is out.
            low, high = _limits(circuit[role]['model'])[key.upper()]
            snap = lambda x: round(x * 1e9 / GRID_NM) * GRID_NM
            forward, backward = snap(old * (1 + LEVER_STEP)), max(snap(old * (1 - LEVER_STEP)), low)
            target[key] = (backward if forward > high or forward == snap(old) else forward) * 1e-9
        else:
            target[key] = old * (1 + LEVER_STEP)
        try:
            after = simulate(changed, library, corner)
        except RuntimeError:
            levers[name] = None
            continue
        step = (target[key] - old) / old if role else after['devices']['m5']['id'] / base['devices']['m5']['id'] - 1
        slopes = {metric: None if not step or None in (base[metric], after[metric]) else
                  (after[metric] - base[metric]) / step for metric in ('gain_db', 'gbw_hz', 'pm_deg', 'headroom_v')}
        levers[name] = {metric: None if slope is None else
                        {'direction': 'up' if slope > 0 else 'down' if slope < 0 else 'flat', 'sensitivity': slope}
                        for metric, slope in slopes.items()}
    return levers


def _check_spec(spec, lut, corner):
    """Return the tables, or an UNSUPPORTED record; malformed input raises."""
    families = spec.get('nfet', 'nfet_core'), spec.get('pfet', 'pfet_core')
    for key in spec:
        quantity = ('ft' if key.startswith('ft_') else 'flicker_noise' if 'flicker' in key else
                    'noise' if 'noise' in key else None)
        limits = [qualification_limit(family, corner, 27.0, quantity) for family in families] if quantity else []
        if any(limits):  # A high-threshold limit of either polarity wins over the generic one.
            return unsupported(min(filter(None, limits), key=lambda limit: '-HVT-' not in limit), key)
    if set(REQUIRED) - set(spec) or set(spec) - set(REQUIRED) - set(OPTIONAL):
        raise ValueError(f'spec needs {REQUIRED} and allows {OPTIONAL}')
    if families[0][0] != 'n' or families[1][0] != 'p':
        raise ValueError('nfet and pfet must name families of those polarities')
    for key, value in spec.items():
        if key not in ('nfet', 'pfet') and (type(value) not in (int, float) or not 0 <= value < math.inf
                                            or (value == 0 and key in ('vdd', 'cload_f', 'gbw_hz_min'))):
            raise ValueError(f'{key} must be a finite number in range')
    for family in families:
        if limit := ('ANA-THKOX-SIZING' if '_thkox' in family else
                     qualification_limit(family, corner, 27.0, vdd=spec['vdd'])):
            return unsupported(limit, f'{family} at {corner}, {spec["vdd"]} V')
    for family, table in ((family, lut[family]) for family in families):
        if (table.family, table.corner, table.temperature_c, len(table.axes)) != (family, corner, 27.0, 5):
            raise ValueError(f'lut[{family!r}] is not the 5D table of {family} at {corner}, 27 C')
    return tuple(lut[family] for family in families)


def size_ota5t(spec, lut, corner='tt', *, library=LIBRARY):
    """Return PASS (ngspice-confirmed), FAIL with levers or UNSUPPORTED; lut maps family to Table."""
    if isinstance(tables := _check_spec(spec, lut, corner), dict):
        return tables
    for table in tables:
        if table.metadata.get('library_sha256') != identity(SealedCard(table.family, library))['library_sha256']:
            raise ValueError('table and replay library differ')
    n, p = tables
    if spec['vdd'] > min(n.axes[3][-1], p.axes[3][-1]):
        return unsupported('ANA-LUT-BOUNDS', f'vdd={spec["vdd"]} above the tabulated Vds')
    lengths = {role: [float(l) for l in table.axes[1] if l >= 1e-7] for role, table in (('pair', n), ('load', p))}
    lengths['tail'] = [float(l) for l in n.axes[1] if l in (2e-7, 5e-7)]
    if empty := [role for role, values in lengths.items() if not values]:
        return unsupported('ANA-LUT-BOUNDS', f'the tables hold no length that is tried for {empty}')
    found, refused = [], {}
    for combo in product(*lengths.values(), *GM_ID.values()):  # FAIL does not prove that no sizing exists.
        try:
            item = _candidate(spec, n, p, dict(zip(lengths, combo[:3])), dict(zip(GM_ID, combo[3:])))
        except _Refused as reason:
            refused[str(reason)] = refused.get(str(reason), 0) + 1
            continue
        miss = sum(max(0, spec[key] - item['predicted'][key.removesuffix('_min')]) / max(spec[key], 1)
                   for key in ('gain_db_min', 'pm_deg_min'))
        area = sum(part['w'] * part['l'] for part in item['devices'].values())
        found.append((miss, item['predicted']['i_tail_a'], area, len(found), item))
    if not found:
        limit = 'ANA-HEADROOM' if refused.get('ANA-HEADROOM') else max(refused, key=refused.get)
        return unsupported(limit, f'no candidate; refusals {refused}')
    targets, first = {key: spec[key] for key in TARGETS}, None
    for *_, item in sorted(found, key=lambda entry: entry[:4])[:REPLAYS]:  # Only an ngspice result can PASS.
        measured = simulate(item['circuit'], library, corner)
        result = {'status': 'PASS', **item, 'measured': measured, 'failures': judge(measured, targets),
                  'targets': targets, 'corner': corner}
        if not result['failures']:
            return result
        first = first or (result if measured['headroom_v'] >= spec['headroom_v_min'] else None)  # Below it: no FAIL.
    if first is None:
        return unsupported('ANA-HEADROOM', 'ngspice measured too little headroom in every replayed candidate')
    first.update(status='FAIL', levers=measure_levers(first['circuit'], first['measured'], corner, library))
    return first
