# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Z-Probe card: audit 5D gm/Id tables, size a 5T and a folded-cascode OTA from them, replay both in ngspice 44.2."""
import copy, fractions, io, math, os, re, shutil, subprocess, tempfile, types, zipfile, zlib
from hashlib import sha256
from itertools import product
from pathlib import Path

import numpy as np

from checks.analog.matching_card import publish
from checks.common import single_thread_env
from checks.evidence_schema import validate_receipt
from examples.analog.bundle_sizing.replay import DEVICES, TARGETS, _response, judge
from generators.analog import sizing
from models.fit import gm_id_lut as lut, v40_pipeline
from tools.strict_io import canonical_json, parse_strict_json, safe_path

ROOT = lut.ROOT
GRID_PM = next(r['value'] for r in parse_strict_json((ROOT / 'tech/rules.json').read_bytes(), 'rules')['rules'] if r['id'] == 'GRID.1'); GRID = GRID_PM / 1e12  # GRID.1 in pm, and in metres: every drawn W and L sits on it.
_snap, _off_grid = lambda v: float(fractions.Fraction(round(v / GRID) * GRID_PM, 10**12)), lambda v: abs(v - _snap(v)) > 4 * math.ulp(_snap(v))  # The nearest legal grid point as its exact float64; off the grid by more than unit-conversion rounding (a few ULPs), as the MOS PCell judges.
CAL_L = 1.2e-7  # The folded cascode is drawn at the calibrated 120 nm only.
PELGROM_TOL = .10  # The library's delvto moves Vgs by 1.07 to 1.08 times its value at this bias; 10 % allows that.
INCLUSION_LIMITS = {'gm_id': .03, 'id_w': .12, 'gm_gds': .12, 'vdsat': .02, 'vth': .02, 'ft': .12, 'cgg_w': .15}  # Project limits; ft and cgg_w: clean real tables measure <= 5.9 % and 8.2 %.
FC_GM_ID = {'pair': (16, 12), 'cascode': (14, 10)}  # Candidates, in 1/V. Source, tail and mirror use GM_FIXED.
GM_FIXED, SRC_VSD, Z0 = 10, .25, .2  # 1/V; source Vsd and mirror Vds in V (project values).
QUANTITIES = (set(lut.UNITS) - set(lut.AXES_5D)) | {'flicker_noise', 'noise', 'thermal_noise'}  # Table quantities and the named refusals.
ROLES = ('tail', 'pair', 'src', 'pcas', 'ncas', 'mir')
# name: (role, drain, gate, source, body)
FC = {'m0': ('tail', 'tail', 'bn1', '0', '0'), 'm1': ('pair', 'x1', 'inp', 'tail', '0'),
      'm2': ('pair', 'x2', 'inn', 'tail', '0'), 'm3': ('src', 'x1', 'bp1', 'vdd', 'vdd'),
      'm4': ('src', 'x2', 'bp1', 'vdd', 'vdd'), 'm5': ('pcas', 'y1', 'bp2', 'x1', 'vdd'),
      'm6': ('pcas', 'out', 'bp2', 'x2', 'vdd'), 'm7': ('ncas', 'y1', 'bn2', 'z1', '0'),
      'm8': ('ncas', 'out', 'bn2', 'z2', '0'), 'm9': ('mir', 'z1', 'y1', '0', '0'),
      'm10': ('mir', 'z2', 'y1', '0', '0')}
OP_NAMES = ('id', 'gm', 'vds', 'vdsat', 'vgs')
MALFORMED = (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError)  # Bad input: a receipt, never a crash.
NUMBER = r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?'
WARNED = re.compile(r'(?im)\b(error|fatal|warning)\b|could not find|no such|aborted|singular')


def limit_id(code):
    """Map a table refusal code to the id declared in models/capabilities.json."""
    return ('limit.high-threshold-transistors' if '-HVT-' in code else
            'limit.thick-oxide-transistors' if '-THKOX-' in code else 'limit.analog-examples')


def calibrated_lengths(family):
    """Drawn length in nm -> A_VT in mV*um where mismatch is calibrated; empty where it is not."""
    option = family.rsplit('_', 1)[1]
    mos = parse_strict_json((ROOT / 'tech/variation.json').read_bytes(), 'variation')['local']['mos']
    if option == 'core':
        return {int(nm): row['A_VT_mv_um'] for nm, row in mos[family]['by_drawn_length_nm'].items()}
    if option == 'thkox':
        contract = parse_strict_json((ROOT / f'devices/thkox/{family}.json').read_bytes(), family)
        return dict.fromkeys(contract['parameters']['L']['values'], mos[family]['A_VT_mv_um'])
    return {}


def pelgrom_sigma_v(family, w_m, l_m):
    """Single-device sigma(Vt) = A_VT / sqrt(2 W L) (tools/zpdk45_mc.py), only at a calibrated length."""
    if not all(type(x) in (int, float) and 0 < x < 1 for x in (w_m, l_m)):  # Metres: finite, positive, below 1 m.
        raise ValueError('W and L must be positive lengths below 1 m')
    a_vt = calibrated_lengths(family).get(round(l_m * 1e9)) if abs(l_m * 1e9 - round(l_m * 1e9)) < 1e-6 else None
    if a_vt is None: raise ValueError(f'{family} has no calibrated mismatch at L={l_m:g} m')
    return a_vt * 1e-3 / math.sqrt(2 * (w_m * 1e6) * (l_m * 1e6))


def refusal(family='nfet_core', quantity=None, corner='tt', mc_l_m=None, mc_w_m=None):
    """Return (code, limit_id, detail) for a request outside the qualified range, else None. Never a number."""
    if family not in v40_pipeline.FAMILIES:  # An unknown family is malformed input, not an unqualified one.
        raise ValueError(f'unknown device family {family!r}')
    if quantity is not None and not (type(quantity) is str and quantity in QUANTITIES):  # Unknown or malformed: never a sizing PASS.
        raise ValueError(f'unknown quantity {quantity!r}')
    if quantity and (code := lut.qualification_limit(family, corner, 27.0, quantity)):
        return code, limit_id(code), f'{family} {quantity}'
    if mc_w_m is not None and mc_l_m is None:  # A width alone names no sized geometry, valid or not.
        return 'ANA-MC-GEOMETRY', limit_id(''), f'mismatch evidence covers the sized nfet_core input pair at L=120 nm only, not W={mc_w_m!r} without L'
    if mc_l_m is not None:
        try:
            pelgrom_sigma_v(family, 1e-6 if mc_w_m is None else mc_w_m, mc_l_m)
        except ValueError as error:
            code = 'ANA-HVT-PVT' if family.endswith('_hvt') else 'ANA-MC-LENGTH'
            return code, limit_id(code), str(error)
        if (family, mc_w_m, round(mc_l_m * 1e9)) != ('nfet_core', None, 120):  # The only mismatch evidence is the replayed nFET pair, sized by the card, at 120 nm.
            return 'ANA-MC-GEOMETRY', limit_id(''), f'mismatch evidence covers the sized nfet_core input pair at L=120 nm only, not {family} W={mc_w_m} L={mc_l_m:g} m'
    if family not in ('nfet_core', 'pfet_core'): return 'ANA-FAMILY-NO-TABLE', limit_id(''), f'{family} has no table here'  # Only the two core tables are audited.
    return None


def load_table(path):
    """Official Table(path) plus the card's contract on the arrays as stored (Table() broadcasts some): 5D, '<f8', grid shapes, finite."""
    try:
        blob = Path(path := safe_path(path)).read_bytes()  # One read: the checks below and the returned table both come from these bytes.
        with np.load(io.BytesIO(blob), allow_pickle=False) as data:
            raw = {name: data[name] for name in data.files if name != 'metadata'}
        table = lut.Table(io.BytesIO(blob)); table.snapshot = blob  # The bytes the card verified; its controls reuse them.
        entries, names, grid = table.metadata['arrays'], table.metadata['axes'], tuple(len(axis) for axis in table.axes)
        version = table.metadata.get('schema_version')  # Exactly the integer 1: not JSON true, not 1.0.
        if type(version) is not int or version != 1 or table.metadata.get('simulator') != 'ngspice-44.2':  # What the official writer declares.
            raise ValueError('unsupported schema_version or simulator declaration')
        if names != list(lut.AXES_5D) or set(raw) != set(entries) or set(raw) != set(lut.UNITS) or not min(grid):
            raise ValueError('expected a 5D table with every official axis (none empty) and quantity array')
        for name, array in raw.items():
            if array.dtype != np.dtype('<f8') or entries[name].get('dtype') != '<f8' or list(array.shape) != entries[name]['shape'] \
                    or array.shape != ((grid[names.index(name)],) if name in names else grid) or entries[name].get('unit') != lut.UNITS.get(name):
                raise ValueError(f'{name}: expected <f8 data of the recorded shape, of the grid and in {lut.UNITS.get(name)!r}')
            if np.isinf(array).any(): raise ValueError(f'{name}: infinite value')
        on = raw['id_w'] != 0  # The generator needs Cgg > 0 and defines ft = gm / (2 pi Cgg) wherever there is current; the audit measures both.
        with np.errstate(all='ignore'):
            if not (raw['cgg_w'] > 0).all() or not np.allclose(raw['ft'][on], (raw['gm_id'] * raw['id_w'] / (2 * np.pi * raw['cgg_w']))[on], rtol=1e-6, atol=0):
                raise ValueError('cgg_w must be positive and ft must equal gm_id * id_w / (2 pi cgg_w)')
        for name in set(raw) - set(names):  # Only Id = 0 may be NaN, and only in the ratios.
            if (np.isnan(raw[name]) if name in ('vth', 'vdsat', 'id_w', 'cgg_w') else np.isnan(raw[name]) & (raw['id_w'] != 0)).any():
                raise ValueError(f'{name}: undefined value away from the zero-current points')
        if not (raw['vdsat'] >= 0).all() or not (raw['id_w'] >= 0).all(): raise ValueError('vdsat and id_w: stored as nonnegative magnitudes (abs(Id) / W), as the writer does')
        if any(not np.isfinite(a).all() or np.any(np.diff(a) <= 0) for a in table.axes):
            raise ValueError('axes must be finite and strictly increasing')
        if table.axes[2][0] < 0 or table.axes[3][0] < 0 or table.axes[4][-1] > 0:  # The writer's bias domain: Vgs, Vds >= 0 and Vbs <= 0.
            raise ValueError('axes outside the official bias domain (Vgs, Vds >= 0, Vbs <= 0)')
        lim = v40_pipeline.geometry(table.family)  # The family's declared device limits, in metres.
        if any(not lim[f'{k}min'] * (1 - 1e-9) <= table.axes[i][j] <= lim[f'{k}max'] * (1 + 1e-9) for i, k in enumerate('wl') for j in (0, -1)): raise ValueError('W or L axis outside the family device limits')
        if any(_off_grid(v) for axis in table.axes[:2] for v in axis) or any(len({_snap(v) for v in axis}) < len(axis) for axis in table.axes[:2]): raise ValueError('W or L axis off the drawing grid, or two points on one grid point')  # The MOS PCell rejects an off-grid W or L.
        for k in (0, 1): table.axes[k] = table.arrays[table.metadata['axes'][k]] = np.array([_snap(v) for v in table.axes[k]])  # On-grid axes become the exact grid floats (200 * 1e-9 is 1 ULP off 2e-7).
    except (OSError, EOFError, zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, *MALFORMED) as error:  # RuntimeError: an encrypted member.
        raise ValueError(f'{Path(str(path)).name}: not a verified table ({error!r})') from error
    return table


def _at_length(table, length):
    """A view of the table that holds only the tabulated length (the held-out draw then stays on it), or None."""
    if not (index := np.flatnonzero(np.isclose(table.axes[1], length, rtol=1e-9, atol=0))).size: return None
    view, keep = copy.copy(table), slice(int(index[0]), int(index[0]) + 1)
    view.axes = [axis[keep] if k == 1 else axis for k, axis in enumerate(table.axes)]
    view.arrays = {name: view.axes[table.metadata['axes'].index(name)] if name in table.metadata['axes'] else array[:, keep]
                   for name, array in table.arrays.items()}
    return view


def _inclusion(table, samples, library, evaluator, tag=''):
    """Held-out errors against live ngspice; returns (metrics, failures). No saturated comparison, or a dropped one, fails."""
    found = lut.verify_inclusion(table, lut.SealedCard(table.family, library, table.corner), evaluator, samples=samples)
    metrics, failures, counts = {}, [], {}
    for name, limit in INCLUSION_LIMITS.items():
        saturated = found['errors'].get(name, {}).get('saturated', {})
        error, counts[name] = (saturated.get('max_relative') if saturated.get('count') else None), saturated.get('count', 0)
        if error is None or not error <= limit:  # An empty region never passes.
            failures.append(f'{table.family}{tag} {name}: held-out error {error} above {limit} or no saturated point')
        if error is not None:
            metrics[f'{table.family}{tag}_{name}_sat_max_rel'] = error
    if len(set(counts.values())) > 1:  # Every saturated live point has nonzero current, so all five comparisons are eligible there.
        failures.append(f'{table.family}{tag}: held-out comparisons were dropped {counts}')
    return metrics, failures


def _ngspice(explicit=None):
    """The simulator to run, whichever way it was named: its version command must succeed and report 44.2."""
    prefix = os.environ.get('TOOLS_PREFIX')
    path = shutil.which(explicit or os.environ.get('NGSPICE') or (f'{prefix}/bin/ngspice' if prefix else 'ngspice')); path = path and os.path.abspath(path)  # Replays run in a scratch directory.
    probe = subprocess.run([path, '-n', '-Dno_spinit', '--version'], capture_output=True, text=True, timeout=10) if path else None
    if not probe or probe.returncode or not re.search(r'\bngspice-44\.2(?![\w.-])', probe.stdout):
        raise RuntimeError('pinned ngspice 44.2 is required')
    return path


def _unexpected(log, returncode=0):
    """True when a simulator run failed or printed anything but the known model-card note."""
    return bool(returncode) or bool(WARNED.search(re.sub(r'(?m)^Warning: (?:nsub|xt) is ignored because k1 or k2 is given\.$', '', log)))


def _bound(function, scope):
    """A copy of `function` that resolves its module-level names in `scope`: one call's replacement, never a process-wide patch."""
    copy = types.FunctionType(function.__code__, scope, function.__name__, function.__defaults__, function.__closure__)
    copy.__kwdefaults__ = function.__kwdefaults__; return copy


class _Held(lut.BatchEvaluator):
    """The held-out evaluator: run by the verified binary, and every simulation it makes is held to the card's warning rule."""

    def run(self, circuit, commands, outputs):
        real = subprocess.run
        def strict(*args, **kwargs):
            done = real(*args, **kwargs)
            if _unexpected(log := done.stdout + done.stderr): raise RuntimeError(f'ngspice warned:\n{log[-2000:]}')
            return done
        base = lut.BatchEvaluator.run
        return _bound(base, base.__globals__ | {'subprocess': types.SimpleNamespace(run=strict)})(self, circuit, commands, outputs)


def _sizer(simulator):
    """generators.analog.sizing as a private copy that replays with `simulator`, so overlapping calls never share a replacement."""
    scope = vars(sizing) | {'simulate': simulator}
    scope.update({k: _bound(f, scope) for k, f in vars(sizing).items() if isinstance(f, types.FunctionType) and f.__module__ == sizing.__name__})
    knobs = {f'{k.upper()}_{r}': (r, k) for k in 'wl' for r in ('pair', 'load', 'tail')} | {'I_tail': (None, 'ibias_a')}
    scope['measure_levers'] = lambda circuit, base, corner, library: _perturb(circuit, base, knobs, lambda c: simulator(c, library, corner))  # Grid-legal steps, not the sizer's 1.2 factor.
    return types.SimpleNamespace(**scope)


def _run(deck, ngspice, ac):
    """Run a deck in a scratch directory that is always removed; return the log and the finite AC rows."""
    with tempfile.TemporaryDirectory() as work:
        Path(work, 'ota.cir').write_text('\n'.join(deck))
        try:
            run = subprocess.run([ngspice, '-n', '-Dno_spinit', '-b', 'ota.cir'], cwd=work, capture_output=True,
                                 text=True, timeout=600, env=single_thread_env())
            if _unexpected(log := run.stdout + run.stderr, run.returncode): raise RuntimeError(f'ngspice failed or warned:\n{log[-2000:]}')
            rows = [list(map(float, line.split())) for line in Path(work, 'ac.txt').read_text().splitlines()] if ac else []
        except (ValueError, OSError, subprocess.SubprocessError) as error:  # No output, a timeout or unreadable numbers.
            raise RuntimeError(f'simulation produced no usable result: {error!r}') from error
    if ac and (len(rows) < 2 or any(len(row) != 3 or not all(map(math.isfinite, row)) or row[0] <= 0 for row in rows)
               or any(b[0] <= a[0] for a, b in zip(rows, rows[1:]))):
        raise RuntimeError('AC sweep is short, nonfinite or not increasing in frequency')
    return log, rows


def _response_of(rows):
    """Gain, unity-gain frequency and phase margin of finite AC rows; an unusable crossing (zero magnitude) is a RuntimeError."""
    try:
        return _response([(row[0], complex(row[1], row[2])) for row in rows])
    except (ArithmeticError, ValueError) as error:
        raise RuntimeError(f'AC response unusable: {error!r}') from error


def _operating_point(log, devices):
    printed = re.findall(rf'(?m)^@(m\d+)\[(\w+)\] = ({NUMBER})\s*$', log)  # Anything else is absent, hence incomplete.
    op = {name: {key: abs(float(value)) for owner, key, value in printed if owner == name} for name in devices}
    if any(set(v) != set(OP_NAMES) or not all(map(math.isfinite, v.values())) for v in op.values()): raise RuntimeError('incomplete operating point')
    return op


def _simulate_5t(circuit, library, corner, ngspice):
    """The five-transistor replay of examples/analog/bundle_sizing, run by the verified binary with the card's checks."""
    if corner not in ('tt', 'ss', 'ff', 'sf', 'fs'): raise ValueError(f'unknown corner {corner!r}')
    c, number = circuit, lambda value: format(float(value), '.17g')
    deck = ['five-transistor OTA replay', '.temp 27', f'.lib "{Path(library).resolve()}" {corner}', f'vdd vdd 0 {number(c["vdd"])}',
            f'ib vdd bias dc {number(c["ibias_a"])}', f'vip inp 0 dc {number(c["vicm"])} ac 0.5',
            f'vin inn 0 dc {number(c["vicm"])} ac -0.5', f'cl out 0 {number(c["cload_f"])}', *[f'{name} {" ".join(nodes)} {c[role]["model"]} w={number(_snap(c[role]["w"]))} l={number(_snap(c[role]["l"]))}'
             for name, (role, *nodes) in DEVICES.items()], '.control', 'set numdgt=17', 'op',
            *(f'print @{name}[{key}]' for name in DEVICES for key in OP_NAMES), 'ac dec 100 1 1e11', 'wrdata ac.txt v(out)',
            'quit', '.endc', '.end', '']
    log, rows = _run(deck, ngspice, True)
    op = _operating_point(log, DEVICES)
    result = {**_response_of(rows), 'devices': op, 'headroom_v': min(v['vds'] - v['vdsat'] for v in op.values())}
    if not all(math.isfinite(v) for k, v in result.items() if k != 'devices' and v is not None): raise RuntimeError('nonfinite measurement')
    return result


def _fc_candidate(spec, n, p, gm_pair, gm_cascode):
    """Bias and size the folded cascode at CAL_L from the tables: ideal gate biases, unity-ratio mirror."""
    vdd, vicm, vout = spec['vdd'], spec['vicm'], spec['vdd'] / 2
    gm = 2 * math.pi * spec['gbw_hz_min'] * sizing.GBW_MARGIN * spec['cload_f']
    ip, x, (top, nmax) = gm / gm_pair, spec['vdd'] - SRC_VSD, (min(vdd, t.axes[2][-1]) for t in (p, n))
    solve = lambda table, current, target, bias, span, above='ANA-LUT-BOUNDS': sizing._solve(table, CAL_L, current, target, bias, (.2, span), above)
    mir = solve(n, ip, GM_FIXED, lambda v: (Z0, 0.0), nmax)
    y = mir['vgs_v']
    if y <= Z0 or x <= y: raise sizing._Refused('ANA-HEADROOM')
    ncas = solve(n, ip, gm_cascode, lambda v: (y - Z0, -Z0), nmax)
    src = solve(p, 2 * ip, GM_FIXED, lambda v: (SRC_VSD, 0.0), top)
    pcas = solve(p, ip, gm_cascode, lambda v: (x - y, -SRC_VSD), top)
    pair = solve(n, ip, gm_pair, lambda v: (x - vicm + v, v - vicm), min(vicm, nmax), 'ANA-HEADROOM')
    vtail = vicm - pair['vgs_v']
    if vtail <= 0 or pair['vds_v'] <= 0: raise sizing._Refused('ANA-HEADROOM')
    tail = solve(n, 2 * ip, GM_FIXED, lambda v: (vtail, 0.0), min(vdd, nmax))
    parts = {'tail': tail, 'pair': pair, 'src': src, 'pcas': pcas, 'ncas': ncas, 'mir': mir}
    headroom = min(pair['vds_v'] - pair['vdsat_v'], vtail - tail['vdsat_v'], SRC_VSD - src['vdsat_v'], x - vout - pcas['vdsat_v'], x - y - pcas['vdsat_v'], vout - Z0 - ncas['vdsat_v'], y - Z0 - ncas['vdsat_v'], Z0 - mir['vdsat_v'])
    if headroom < spec['headroom_v_min']: raise sizing._Refused('ANA-HEADROOM')
    cascode_gm = lambda part: part['gm_id'] * part['id_a'] / part['gds_s']  # gm/gds of a cascode device
    up, down = cascode_gm(pcas) / (pair['gds_s'] + src['gds_s']), cascode_gm(ncas) / mir['gds_s']
    return {'circuit': {'vdd': vdd, 'vicm': vicm, 'vout': vout, 'cload_f': spec['cload_f'],
                        'bias': {'bn1': tail['vgs_v'], 'bp1': vdd - src['vgs_v'], 'bp2': x - pcas['vgs_v'], 'bn2': Z0 + ncas['vgs_v']},
                        **{role: {'model': part['model'], 'w': part['w'], 'l': CAL_L} for role, part in parts.items()}},
            'predicted': {'gain_db': 20 * math.log10(gm * up * down / (up + down)), 'headroom_v': headroom}}


def _replay_fc(circuit, library, corner, ngspice, shift=0.0, ac=True):
    """Unity-gain DC servo (huge inductor, ac-grounded inn) around the OTA; returns op, ac metrics and offset."""
    c, number = circuit, lambda value: format(float(value), '.17g')
    deck = ['folded-cascode OTA replay', '.options reltol=1e-9 abstol=1e-15 vntol=1e-12', '.temp 27', f'.lib "{Path(library).resolve()}" {corner}', f'vdd vdd 0 {number(c["vdd"])}',
            *(f'v{name} {name} 0 {number(value)}' for name, value in c['bias'].items()),
            f'vip inp 0 dc {number(c["vicm"])} ac 1', f'cl out 0 {number(c["cload_f"])}',
            'lfb out fb 1e12', f'vsh inn fb {number(c["vicm"] - c["vout"])}', 'cb inn 0 1']
    for name, (role, *nodes) in FC.items():
        offset = f' delvto={number(shift)}' if shift and name == 'm1' else ''
        deck.append(f'{name} {" ".join(nodes)} {c[role]["model"]} w={number(_snap(c[role]["w"]))} l={number(_snap(c[role]["l"]))}{offset}')
    deck += ['.control', 'set numdgt=17', 'op', *(f'print @{name}[{key}]' for name in FC for key in OP_NAMES), 'let vos = v(inp) - v(inn)', 'print vos', *(['ac dec 40 1 1e10', 'wrdata ac.txt v(out)'] if ac else []), 'quit', '.endc', '.end', '']
    log, rows = _run(deck, ngspice, ac)
    op = _operating_point(log, FC)
    if not (vos := re.search(rf'(?m)^vos = ({NUMBER})\s*$', log)):  # nan, inf or text do not match: no value, no result.
        raise RuntimeError('incomplete operating point')
    result = {'devices': op, 'vos_v': float(vos.group(1)), 'gain_db': None, 'gbw_hz': None, 'pm_deg': None, 'headroom_v': min(v['vds'] - v['vdsat'] for v in op.values())}
    if rows: result.update(_response_of(rows))
    if not all(math.isfinite(v) for k, v in result.items() if k != 'devices' and v is not None): raise RuntimeError('nonfinite measurement')
    return result


def _grown(model, value, key):
    """The width or length (key 'w' or 'l') raised about 20 % to a legal grid point within the family's maximum, or None where no legal step exists."""
    top = math.floor(v40_pipeline.geometry(model)[key + 'max'] * (1 + 1e-9) / GRID) * GRID
    return new if (new := min(_snap(_snap(value) * (1 + sizing.LEVER_STEP)), top)) > _snap(value) else None


def _perturb(circuit, base, knobs, probe):
    """Raise each knob {name: (role, key)} about 20 % (a geometry on the grid, a current by the factor); `probe(changed)` replays it. Sensitivity is per the actual step, kept as 'step'."""
    levers = {}
    for name, (role, key) in knobs.items():
        changed = {k: dict(v) if isinstance(v, dict) else v for k, v in circuit.items()}
        if role is None: step, changed[key] = sizing.LEVER_STEP, circuit[key] * (1 + sizing.LEVER_STEP)
        elif (new := _grown(circuit[role]['model'], circuit[role][key], key)) is None:
            levers[name] = {'error': 'no legal grid value above the current one'}; continue
        else: step, changed[role][key] = new / _snap(circuit[role][key]) - 1, new
        try:
            after = probe(changed)
            if role is None: step = after['devices']['m5']['id'] / base['devices']['m5']['id'] - 1  # The current moves with the bias, not by the factor.
        except (RuntimeError, OSError, subprocess.SubprocessError, *MALFORMED) as error:  # A failed probe stays in the evidence.
            levers[name] = {'error': ' '.join(str(error).split())[:120], 'step': step}; continue
        slopes = {m: (after[m] - base[m]) / step for m in ('gain_db', 'gbw_hz', 'headroom_v') if step and None not in (base[m], after[m])}
        levers[name] = {'step': step, **{m: {'direction': 'up' if s > 0 else 'down' if s < 0 else 'flat', 'sensitivity': s} for m, s in slopes.items()}}
    return levers


def _levers(circuit, base, library, corner, ngspice):  # The folded cascode's six widths, each raised about 20 %.
    return _perturb(circuit, base, {f'W_{role}': (role, 'w') for role in ROLES}, lambda changed: _replay_fc(changed, library, corner, ngspice))


def _lever_text(failures, levers):
    """One line per miss, then the most sensitive measured knob for each metric; every knob carries its actual step."""
    out, levers = [f'missed: {f}' for f in failures], levers or {}
    name = lambda k: f'{k} {(p := levers[k]["step"] * 100):+{".1f" if abs(p) >= .1 else ".2g"}} %' if levers[k] and 'step' in levers[k] else k
    out += [f'{name(k)}: measurement unavailable ({v["error"] if v else "the perturbed replay failed"})' for k, v in levers.items() if v is None or 'error' in v]  # A failed probe stored as None is unavailable too.
    for metric in ('gain_db', 'gbw_hz', 'headroom_v'):
        best = max(((abs(v[metric]['sensitivity']), k, v[metric]['direction']) for k, v in levers.items() if v and isinstance(v.get(metric), dict)), default=None)
        if best: out.append(f'{name(best[1])}: {metric} goes {best[2]} ({best[0]:.4g} per unit increase)')
    return out or ['Inspect the failed bench']


def size_fc(spec, tables, corner, library, ngspice):
    """Return a dict with status PASS, FAIL (with measured levers) or UNSUPPORTED (limit_id, detail)."""
    n, p = tables['nfet_core'], tables['pfet_core']; targets, refused, first = {key: spec[key] for key in TARGETS}, {}, None
    if not all(np.isclose(t.axes[1], CAL_L, rtol=1e-9, atol=0).any() for t in (n, p)): return {'status': 'UNSUPPORTED', 'limit_id': 'ANA-LUT-BOUNDS', 'detail': 'tables hold no L=120 nm'}
    for gm_pair, gm_cascode in product(*FC_GM_ID.values()):
        try:
            item = _fc_candidate(spec, n, p, gm_pair, gm_cascode)
        except sizing._Refused as reason:
            refused[str(reason)] = refused.get(str(reason), 0) + 1; continue
        measured = _replay_fc(item['circuit'], library, corner, ngspice)
        failures = judge(measured, targets)
        sigma = pelgrom_sigma_v(n.family, item['circuit']['pair']['w'], CAL_L)
        shifted = _replay_fc(item['circuit'], library, corner, ngspice, shift=sigma, ac=False)
        ratio = abs(shifted['vos_v'] - measured['vos_v']) / sigma
        if not abs(ratio - 1) <= PELGROM_TOL:
            failures.append(f'pelgrom offset replay {ratio:.4g} x sigma, expected 1 +- {PELGROM_TOL}')
        result = {'status': 'FAIL' if failures else 'PASS', **item, 'measured': measured, 'failures': failures, 'pelgrom_sigma_v': sigma, 'pelgrom_ratio': ratio}
        if not failures: return result
        first = first or (result if measured['headroom_v'] >= spec['headroom_v_min'] else None)
    if first is None:
        limit = 'ANA-HEADROOM' if refused.get('ANA-HEADROOM') or not refused else max(refused, key=refused.get)
        return {'status': 'UNSUPPORTED', 'limit_id': limit, 'detail': f'no replayable candidate; refusals {refused}'}
    return first | {'levers': _levers(first['circuit'], first['measured'], library, corner, ngspice)}


class _Simulated(Exception): """A control that must not simulate tried to."""


def _controls(blob, spec, tables, corner, library):
    """Negative controls that need no simulator: each must be refused for the stated reason."""
    controls = []
    record = lambda name, expected, observed: controls.append({'control_id': name, 'expected': expected, 'observed': observed, 'passed': expected == observed})
    try:
        with tempfile.TemporaryDirectory() as work, np.load(io.BytesIO(blob), allow_pickle=False) as data:  # A flipped value under the recorded digest must be rejected; the verified bytes, not the path again.
            arrays = {name: data[name].copy() for name in data.files}; arrays['vth'].flat[0] += 1.0
            np.savez(Path(work, 'tampered.npz'), **arrays)
            try: load_table(Path(work, 'tampered.npz')); observed = 'accepted'
            except ValueError: observed = 'rejected'
    except OSError as error:  # The scratch directory is already removed; the card reports the unfinished control.
        raise RuntimeError(f'negative control tampered_digest not completed: {error!r}') from error
    record('tampered_digest', 'rejected', observed)
    for name, request, code in (('flicker_noise', dict(quantity='flicker_noise'), 'ANA-FLICKER-NOISE'),
                                ('hvt_ft', dict(family='nfet_hvt', quantity='ft'), 'ANA-HVT-FT'), ('mc_l200n', dict(mc_l_m=2e-7), 'ANA-MC-LENGTH')):
        record(name, code, (hit := refusal(corner=corner, **request)) and hit[0] or 'accepted')
    try:  # Refused before any simulation; a simulation attempt is an observed failure, never a run outside the verified binary.
        impossible = _sizer(lambda *args: (_ for _ in ()).throw(_Simulated())).size_ota5t(spec | {'headroom_v_min': 5.0}, tables, corner, library=library); limit = impossible.get('limit_id', impossible['status'])
    except _Simulated:
        limit = 'simulated'
    if limit != 'ANA-LUT-BOUNDS':  # Else the spec is out of range anyway.
        record('impossible_headroom', 'ANA-HEADROOM', limit)
    return controls


def zprobe_card(tables, spec, *, corner='tt', request=None, ngspice=None, samples=64, library=lut.LIBRARY):
    """Audit the nfet_core and pfet_core table paths and replay both OTAs; return a validated receipt."""
    receipt = {'schema_version': 1, 'case_id': 'zprobe_lut_size', 'domain': 'analog', 'metrics': {}, 'limit_ids': [], 'levers': [],
               'consumer_gate': 'ngspice-44.2 replay of the sized circuit', 'negative_controls': [], 'indistinguishable_candidates': [],
               'next_best_probe': None}
    def done(verdict, summary, **fields):
        record = receipt | {'verdict': verdict, 'summary': summary} | fields; record['limit_ids'] = sorted(set(record['limit_ids']))
        validate_receipt(record)
        return validate_receipt(record | {'sha256': sha256(canonical_json(record)).hexdigest()})
    bad = lambda error: done('UNSUPPORTED', f'Input cannot be audited or sized: {error!r}', limit_ids=['limit.analog-examples'], levers=['Supply a request, tables and the spec keys of generators/analog/sizing.py within range'])
    unfinished = lambda text, probe, measurement: done('INCONCLUSIVE', text, levers=['Run with the pinned ngspice 44.2 and free scratch space'], indistinguishable_candidates=['verified', 'unverified'],
                                                      next_best_probe={'probe_id': probe, 'measurement': measurement, 'discriminates': ['verified', 'unverified']})
    try:  # Malformed public input gets a receipt, never an exception.
        if not (request is None or isinstance(request, dict)) or not isinstance(tables, dict) or not (type(samples) is int and samples > 0):
            raise ValueError('request and tables must be mappings and samples a positive integer')  # No held-out point, no audit.
        if (request or {}).get('corner', corner) != corner:
            raise ValueError('the request names another corner than the corner argument')
        hit = refusal(**dict(request or {}, corner=corner))
    except MALFORMED as error:
        return bad(error)
    if hit:
        return done('UNSUPPORTED', f'Refused {hit[0]}: {hit[2]}', limit_ids=[hit[1]], levers=['Request a calibrated length (50, 120 or 400 nm core), a qualified family and no noise value'])
    try:
        if set(tables) != {'nfet_core', 'pfet_core'} or not spec:
            raise ValueError('expected nfet_core and pfet_core tables and a nonempty spec')
        loaded = {family: load_table(path) for family, path in tables.items()}
        if any(t.family != family or t.corner != corner for family, t in loaded.items()):
            raise ValueError('a table is not the one named by its family and corner')
    except (ValueError, TypeError) as error:
        return done('FAIL', f'Table rejected: {error}', levers=['Regenerate the table with models/fit/gm_id_lut.py'])
    try:  # The spec is validated by the sizer's own rules before any control or simulator.
        if not isinstance(spec, dict) or not all(type(k) is str for k in spec) or not all(
                type(spec.get(k, d)) is str and spec.get(k, d) for k, d in (('nfet', 'nfet_core'), ('pfet', 'pfet_core'))):
            raise ValueError('the spec must map text keys to values and name nonempty families')
        if isinstance(checked := sizing._check_spec(spec, loaded, corner), dict):
            return done('UNSUPPORTED', f'{checked["limit_id"]}: {checked["detail"]}', limit_ids=[limit_id(checked['limit_id'])], levers=['Remove the unsupported quantity from the spec'])
        receipt['negative_controls'] = controls = _controls(loaded['nfet_core'].snapshot, spec, loaded, corner, library)
    except RuntimeError as error:  # A control that could not finish (e.g. no space for its scratch file) leaves no verdict.
        return unfinished(str(error), 'tampered_digest_control', 'rerun the tampered-digest negative control with free scratch space')
    except MALFORMED as error:
        return bad(error)
    try:
        ngspice = _ngspice(ngspice)  # The same version check whichever way the binary was named.
        metrics, failures, limits, unsupported = {}, [], [], []
        evaluator = _Held(ngspice, timeout=600)  # The audit runs the verified binary, not a second discovery.
        for table in loaded.values():
            views = [(table, '')] + ([(view, '_l120')] if (view := _at_length(table, CAL_L)) is not None else [])
            for audited, tag in views:
                found = _inclusion(audited, samples, library, evaluator, tag)
                metrics.update(found[0])
                failures += found[1]
        if failures:  # Nothing is sized from a table that failed its audit.
            return done('FAIL', 'Held-out table errors exceed the limits', levers=failures, metrics=metrics | {'samples': samples})
        five = _sizer(lambda circuit, lib, corner_: _simulate_5t(circuit, lib, corner_, ngspice)).size_ota5t(
            spec, loaded, corner, library=library)  # Its candidate replays use the strict runner and this call's binary.
        if five['status'] != 'UNSUPPORTED':
            again = _simulate_5t(five['circuit'], library, corner, ngspice)  # A second, fresh replay judged by the card.
            five['failures'] = judge(again, five['targets'])
            five['status'] = 'FAIL' if five['failures'] else 'PASS'
            metrics |= {f'ota5t_{k}': again[k] for k in ('gain_db', 'gbw_hz', 'pm_deg', 'headroom_v') if again[k] is not None}
        fc = size_fc(spec, loaded, corner, library, ngspice)
        if fc['status'] != 'UNSUPPORTED':
            metrics |= {f'fc_{k}': v for k, v in fc['measured'].items() if type(v) is float}
            metrics |= {'fc_pelgrom_sigma_v': fc['pelgrom_sigma_v'], 'fc_pelgrom_replay_ratio': fc['pelgrom_ratio']}
            wrong = abs(fc['pelgrom_ratio'] / 2 - 1) <= PELGROM_TOL  # A sigma twice too small must not match the replay.
            controls.append({'control_id': 'pelgrom_2x_sigma', 'expected': 'rejected', 'passed': not wrong, 'observed': 'accepted' if wrong else 'rejected'})
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        return unfinished(f'Replay not completed: {error}', 'ngspice_replay', 'ngspice-44.2 op and ac replay')
    except MALFORMED as error:
        return bad(error)
    for name, result in (('ota5t', five), ('fc', fc)):
        if result['status'] == 'UNSUPPORTED':
            unsupported.append(f'{name}: {result["limit_id"]} {result["detail"]}')
            limits.append(limit_id(result['limit_id']))
        elif result['status'] == 'FAIL':
            failures += [f'{name}: {text}' for text in _lever_text(result['failures'], result.get('levers'))]
    metrics |= {'samples': samples, 'controls_passed': sum(c['passed'] for c in controls)}
    if not all(math.isfinite(v) for v in metrics.values()):
        return done('FAIL', 'A measured metric is not finite', levers=['Inspect the replay: no finite value, no PASS'])
    receipt['metrics'] = metrics
    if failures or not all(c['passed'] for c in controls):
        bad = [f'negative control {c["control_id"]} failed' for c in controls if not c['passed']]
        return done('FAIL', 'Table, sizing or replay criteria failed', levers=failures + bad, limit_ids=limits)
    if unsupported:
        return done('UNSUPPORTED', '; '.join(unsupported), limit_ids=limits, levers=['Relax the spec or add the missing grid points to the tables'])
    return done('PASS', 'Tables verified; 5T and folded-cascode sizings confirmed by ngspice replay')


def write_receipt(out, tables, spec, **parameters):
    """Run the card and publish its receipt (mode 0600, in a 0700 parent, never replacing an entry)."""
    publish(out, record := zprobe_card(tables, spec, **parameters))
    return record
