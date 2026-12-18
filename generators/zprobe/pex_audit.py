# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Score native and OpenRCX shadow SPEF against a sealed 3D field-solver reference on interconnect coupons.
An installed FasterCap or FastCap2 runs as a separate process. Capacitances come from its Maxwell matrix, path
resistance and coupling position from the geometry. Fixture matrices are invented numbers that never yield PASS.
Each net is a resistor tree. The coupling position is a first moment: a redistribution that keeps it is not seen.
The orientation check compares two SPEFs of one route, also by location count; a shared misplacement is not seen."""
import hashlib, itertools, math, os, re, shutil, subprocess
from fractions import Fraction; from pathlib import Path

from tools.strict_io import atomic_write_file, canonical_json, parse_strict_json, safe_path
from generators.digital.rcx.spef import read_identity
from generators.zprobe._runtime import single_thread_env
from generators.zprobe.schema import validate_receipt

STACK = Path(__file__).resolve().parents[2] / 'tech/stack.json'
SPLITS, SOURCES, REFERENCE_KIND = ('calibration', 'holdout'), ('bem-oracle', 'synthetic-fixture'), 'zpdk45-pex-3d'
FAMILIES = ('isolated_wire', 'interlayer_parallel', 'finite_orthogonal_crossing', 'line_end_to_end',
            'via_array_stack', 'floating_shield')
# Project values. A caller may tighten them but not loosen them.
TOLERANCES = dict(ctot_rel=0.1, cc_rel=0.15, cg_rel=0.15, r_rel=0.05, loc_abs=0.1, diag_overcap=0.12, cc_floor_f=1e-20)
NUMBER = re.compile(r'\+?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?')
HEADER = {f'*{w}' for w in ('SPEF DESIGN DATE VENDOR PROGRAM VERSION DESIGN_FLOW DIVIDER BUS_DELIMITER '
                            'T_UNIT L_UNIT').split()}
UNITS = {'*C_UNIT': {'FF': 1e-15, 'PF': 1e-12}, '*R_UNIT': {'OHM': 1.0, 'KOHM': 1e3}}
MATRIX_UNITS = dict(farads=1, microfarads=1e-6, nanofarads=1e-9, picofarads=1e-12, femtofarads=1e-15, attofarads=1e-18)
class OracleUnavailableError(RuntimeError):
    """No usable external field-solver binary is configured."""
def _require(condition, message):
    if not condition: raise ValueError(message)
def _digest(value): return hashlib.sha256(canonical_json(value)[:-1]).hexdigest()
def _spef_digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()
def _validate_binary_sha256(digest):
    _require(digest is None or (type(digest) is str and re.fullmatch(r'[0-9a-f]{64}', digest)),
             'binary_sha256: expected 64 lowercase hexadecimal digits or None')
def _path(path): return _require('..' not in Path(path).parts, f'{path}: ".." is not allowed') or safe_path(path)
def _finite(value, label, *, positive=True):
    value = value.get('value') if type(value) is dict else value
    _require(type(value) in (int, float) and abs(value) < 1e99 and math.isfinite(value) and (value > 0 or not positive),
             f'{label}: expected a finite{" positive" if positive else ""} number')
    return float(value)
def _read_stack(stack):  # (ground z, dielectric profile, (calibration, holdout) layer pairs with their via)
    stack = parse_strict_json(STACK.read_bytes(), 'tech/stack.json') if stack is None else stack
    rows = stack.get('rows') if type(stack) is dict else None
    _require(type(rows) is list and rows, 'stack: expected a nonempty rows list')
    parsed = []
    for row in rows:
        name, kind = row.get('name'), row.get('type')
        _require(type(name) is str and kind in ('conductor', 'dielectric'), 'stack: row needs a name and a type')
        low, high = (round(_finite(row.get(k), f'{name}.{k}', positive=False), 3) for k in ('bottom_nm', 'top_nm'))
        _require(low < high and (not parsed or low >= parsed[-1]['top']), f'{name}: rows must ascend in z')
        item = dict(name=name, kind=kind, bottom=low, top=high, eps=_finite(row.get('eps_r'), f'{name}.eps_r'))
        if kind == 'conductor': item['sheet'] = _finite(row.get('sheet_res_ohm_sq'), f'{name}.sheet_res_ohm_sq')
        elif 'via_size_nm' in row: item['via'] = [_finite(row.get(k), k) for k in ('via_size_nm', 'via_res_ohm')]
        parsed.append(item)
    # A conductor resting on the ground level would be shorted to the ground plane, so it is not a routing layer.
    ground = parsed[0]['bottom']
    usable = [i for i, row in enumerate(parsed) if row['kind'] == 'conductor' and row['bottom'] > ground]
    pairs = [parsed[i:i + 3] for i, j in zip(usable, usable[1:]) if j == i + 2 and 'via' in parsed[i + 1]]
    layers = [{pair[0]['name'], pair[2]['name']} for pair in pairs]
    holdout = next((pair for pair, used in zip(pairs, layers) if not used & layers[0]), None)  # no shared layer
    _require(holdout, 'stack: calibration and holdout need two layer-disjoint routing pairs, each joined by a via')
    return ground, [[row['bottom'], row['top'], row['eps']] for row in parsed], (pairs[0], holdout)
def _coupon(family, split, pair):  # boxes [net, x0, y0, z0, x1, y1, z1] in nm; nets driven at low x, low y or low arm
    (low, via_row, up), cal = pair, split == 'calibration'
    thick, zl, zu = low['top'] - low['bottom'], (low['bottom'], low['top']), (up['bottom'], up['top'])
    # The nominal width is half the layer thickness (holdout: the thickness); spacing and length scale with it.
    w, wu = thick / (2 if cal else 1), (up['top'] - up['bottom']) / (2 if cal else 1)
    s, length = thick * (0.5 if cal else 0.75), thick * (20 if cal else 30)
    def box(net, x0, x1, y0, y1, z): return [net, *(round(value, 3) for value in (x0, y0, z[0], x1, y1, z[1]))]
    def wire(layer, run, width, position): return layer['sheet'] * run / width, position
    def at(near, far): return near if cal else far
    floating = []
    if family == 'isolated_wire':
        boxes, nets, overlap = [box('a', 0, length, 0, w, zl)], {'a': wire(low, length, w, None)}, 0.0
    elif family == 'interlayer_parallel':
        x0, x1, y = at(0.05, 0.75) * length, at(0.25, 0.95) * length, at(w + s, 0.0)  # diagonal, then stacked
        boxes, overlap = [box('a', x0, x1, 0, w, zl), box('v', 0, length, y, y + wu, zu)], x1 - x0
        nets = {'a': wire(low, x1 - x0, w, 0.5), 'v': wire(up, length, wu, at(0.15, 0.85))}
    elif family == 'finite_orthogonal_crossing':
        xc, half, overlap = at(0.15, 0.85) * length, length / at(8, 6), w + wu
        boxes = [box('v', 0, length, 0, w, zl), box('a', xc - wu / 2, xc + wu / 2, w / 2 - half, w / 2 + half, zu)]
        nets = {'a': wire(up, 2 * half, wu, 0.5), 'v': wire(low, length, w, at(0.15, 0.85))}
    elif family == 'line_end_to_end':
        other, overlap = length * at(0.5, 0.75), w
        boxes = [box('a', 0, length, 0, w, zl), box('v', length + s, length + s + other, 0, w, zl)]
        nets = {'a': wire(low, length, w, 1.0), 'v': wire(low, other, w, 0.0)}
    elif family == 'via_array_stack':
        (size, via_ohm), (nx, ny) = via_row['via'], at((2, 1), (2, 2))
        edge, gap = (math.ceil(size * k / 5 - 1e-9) * 5 for k in (0.5, 1.25))  # enclosure, cut spacing: whole 5 nm
        px, py = (2 * edge + n * size + (n - 1) * gap for n in (nx, ny))
        xv, run, overlap, left = at(0.2, 0.8) * length, length / 4, px, at(0.2, 0.8) * length - px / 2
        # Both arms leave the via pad away from the victim, which runs past the pad on the lower layer.
        boxes = [box('a', xv - w / 2, xv + w / 2, -run, 0, zl), box('a', left, left + px, 0, py, zl),
                 box('a', left, left + px, 0, py, zu), box('a', xv - wu / 2, xv + wu / 2, -run, 0, zu),
                 box('v', 0, length, py + s, py + s + w, zl)]
        cuts = [(left + edge + (size + gap) * i, edge + (size + gap) * j) for i in range(nx) for j in range(ny)]
        boxes += [box('a', x, x + size, y, y + size, (low['top'], up['bottom'])) for x, y in cuts]
        # Arms count at their width up to the pad; from there the current spreads over the pad width px.
        r_low, r_up = (wire(m, run, width, 0)[0] + wire(m, py / 2, px, 0)[0] for m, width in ((low, w), (up, wu)))
        r_via = via_ohm / (nx * ny); total = r_low + r_via + r_up
        nets = {'a': (total, (r_low + r_via / 2) / total), 'v': wire(low, length, w, at(0.2, 0.8))}
    else:  # floating_shield
        x0, x1, pitch = at(0.1, 0.5) * length, at(0.5, 0.9) * length, w + s
        boxes = [box('a', x0, x1, 0, w, zl), box('s', x0, x1, pitch, pitch + w, zl),
                 box('v', 0, length, 2 * pitch, 2 * pitch + w, zl)]
        nets = {'a': wire(low, x1 - x0, w, 0.5), 'v': wire(low, length, w, at(0.3, 0.7))}
        floating, overlap = ['s'], x1 - x0
    return dict(id=f'{family}.{split}', family=family, split=split, layers=[low['name'], up['name']], boxes=boxes,
                floating=floating, overlap_nm=overlap, mesh_nm=min(w, wu),
                nets={net: dict(r_ohm=r, centroid=x) for net, (r, x) in nets.items()})
def build_coupons(stack=None):
    """Return {coupon_id: descriptor} for every family and split, from tech/stack.json or a caller's stack."""
    ground, profile, pairs = _read_stack(stack)
    coupons = [dict(_coupon(family, split, pairs[i]), ground_z=ground, profile=profile)
               for family, (i, split) in itertools.product(FAMILIES, enumerate(SPLITS))]
    return {coupon['id']: coupon for coupon in coupons}
def __getattr__(name):  # COUPONS is built on first use, so a caller with its own stack needs no tech/stack.json
    if name == 'COUPONS': return build_coupons()
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
class _Exact(float): __init__ = lambda self, value: setattr(self, 'exact', value)  # a float that keeps its exact value
def rotate_coupon_90(coupon):
    """Turn the boxes by 90 degrees, (x, y) -> (-y, x), and move the smallest x and y to 0; z is copied as it is."""
    def exact(value): return getattr(value, 'exact', None) or Fraction(repr(value))  # as written, or kept by a turn
    def span(high, low): return high - low if type(high - low) is int else _Exact(exact(high) - exact(low))  # no grid
    for v in (v for b in coupon['boxes'] for v in b[1:]): type(v) is _Exact or _finite(v, 'box', positive=False)
    left, top = min((b[1] for b in coupon['boxes']), key=exact), max((b[5] for b in coupon['boxes']), key=exact)
    return dict(coupon, boxes=[[net, span(top, y1), span(x0, left), z0, span(top, y0), span(x1, left), z1]
                               for net, x0, y0, z0, x1, y1, z1 in coupon['boxes']])
def emit_bem_coupon(coupon, out_dir, *, stack=None, mesh_level=1, window_scale=1.0):
    """Write <id>.lst and panel files into a private directory (ground plane: conductor g); stack replaces eps."""
    scale, name, boxes, step = _finite(window_scale, 'window_scale'), coupon['id'], coupon['boxes'], coupon['mesh_nm']
    _require(type(mesh_level) is int and 1 <= mesh_level <= 16 and scale >= 1, 'bad mesh_level or window_scale')
    _require(all(box[i] < box[i + 3] for box in boxes for i in (1, 2, 3)), f'{name}: a box collapsed on the grid')
    _require(re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name), 'coupon id: unsafe file name')
    ground, profile = _read_stack(stack)[:2] if stack is not None else (coupon['ground_z'], coupon['profile'])
    out, top = _path(out_dir), max(box[6] for box in boxes)
    margin = max(4 * step, top - ground)  # the ground plane footprint stays fixed; window_scale moves the window only
    x0, y0 = (min(box[i] for box in boxes) - margin for i in (1, 2))
    x1, y1 = (max(box[i] for box in boxes) + margin for i in (4, 5))
    solids, reach = [*boxes, ['g', x0, y0, ground - step, x1, y1, ground]], step + (scale - 1) * margin  # window only
    edges = ((x0 - reach, x1 + reach), (y0 - reach, y1 + reach), (ground - 2 * step, top + scale * margin))
    axes = [sorted({round(v, 3) for v in (*edges[a], *(b[i] for b in solids for i in (a+1, a+4)))}) for a in (0, 1, 2)]
    axes[2] = sorted({*axes[2], *(z for z, _, _ in profile if edges[2][0] < z < edges[2][1])})
    cells, conductors, interfaces = {}, {}, {}  # rectilinear grid: each cell is one conductor or one permittivity
    for index in itertools.product(*(range(len(marks) - 1) for marks in axes)):
        mid = [(axes[a][i] + axes[a][i + 1]) / 2 for a, i in enumerate(index)]
        nets = {box[0] for box in solids if all(box[1 + a] < mid[a] < box[4 + a] for a in range(3))}
        _require(len(nets) <= 1, f'{name}: conductors overlap')
        eps = next((e for _, high, e in profile if mid[2] < high), profile[-1][2])
        cells[index] = (nets.pop(), None) if nets else (None, eps)
    for index, axis in itertools.product(cells, range(3)):
        here, there = cells[index], cells.get(index[:axis] + (index[axis] + 1,) + index[axis + 1:])
        if there is None: continue
        _require(not (here[0] and there[0]) or here[0] == there[0], f'{name}: different nets touch')
        if bool(here[0]) != bool(there[0]):
            net, outer = (here[0], there[1]) if here[0] else (there[0], here[1])
            panels = conductors.setdefault(outer, [])
        elif not here[0] and axis == 2 and here[1] != there[1]:
            net, panels = 'i', interfaces.setdefault((there[1], here[1], axes[2][index[2] + 1]), [])
        else: continue
        u, v = [a for a in range(3) if a != axis]
        lows = [axes[a][index[a] + (a == axis)] for a in range(3)]
        spans = [axes[a][index[a] + 1] - axes[a][index[a]] for a in (u, v)]
        counts = [max(1, math.ceil(span * mesh_level / step - 1e-9)) for span in spans]
        for i, j in itertools.product(*map(range, counts)):
            points = [{u: lows[u] + spans[0] * (i + di) / counts[0], v: lows[v] + spans[1] * (j + dj) / counts[1],
                       axis: lows[axis]} for di, dj in ((0, 0), (1, 0), (1, 1), (0, 1))]
            panels.append(f'Q {net} ' + ' '.join(f'{point[a] * 1e-9:.9g}' for point in points for a in range(3)))
    lines, files = [f'* {name} mesh_level={mesh_level} window_scale={scale:g}'], {}
    middle = f'{(x0 + x1) * 5e-10:.9g} {(y0 + y1) * 5e-10:.9g}'
    for number, (outer, panels) in enumerate(sorted(conductors.items())):
        files[f'{name}.c{number}.qui'] = panels
        lines.append(f'C {name}.c{number}.qui {outer:.9g} 0 0 0' + ' +' * (number + 1 < len(conductors)))
    for number, ((above, below, z), panels) in enumerate(sorted(interfaces.items())):
        files[f'{name}.d{number}.qui'] = panels
        lines.append(f'D {name}.d{number}.qui {above:.9g} {below:.9g} 0 0 0 {middle} {(z + step) * 1e-9:.9g}')
    files = {**{file_name: [f'0 {name}', *panels] for file_name, panels in files.items()}, f'{name}.lst': lines}
    for file_name, text in files.items(): atomic_write_file(out / file_name, '\n'.join([*text, '']).encode('ascii'))
    return out / f'{name}.lst'
def _check_maxwell(names, matrix):  # finite, symmetric, positive definite; returns the symmetrized copy
    size = len(names)
    _require(size and len(set(names)) == size and type(matrix) is list and len(matrix) == size and all(
        type(row) is list and len(row) == size and {*map(type, row)} <= {int,float} for row in matrix), 'not square')
    result = [[_finite(value, 'matrix entry', positive=i == j) for j, value in enumerate(row)]
              for i, row in enumerate(matrix)]  # the diagonal must be positive
    for i, j in itertools.combinations(range(size), 2):
        noise, a, b = 1e-3 * math.sqrt(result[i][i] * result[j][j]), result[i][j], result[j][i]
        _require(abs(a - b) <= 0.02 * max(abs(a), abs(b)) + noise, 'matrix: not symmetric')
        _require(max(a, b) <= noise, 'matrix: positive coupling term')
        result[i][j] = result[j][i] = (a + b) / 2
    lower = [[0.0] * size for _ in range(size)]
    for i, j in ((i, j) for i in range(size) for j in range(i + 1)):
        rest = result[i][j] - math.fsum(lower[i][k] * lower[j][k] for k in range(j))
        _require(i != j or rest > 0, 'matrix: not positive definite')
        lower[i][j] = math.sqrt(rest) if i == j else rest / lower[j][j]
    return result
def parse_maxwell(text):
    """Return {'conductors', 'matrix_f'} from the last capacitance matrix a FasterCap or FastCap2 log prints."""
    lines = [line.strip() for line in text.splitlines()]
    starts = [i for i, line in enumerate(lines) if line.startswith(('Capacitance matrix is', 'CAPACITANCE MATRIX, '))]
    _require(starts and starts[-1] + 1 < len(lines), 'oracle output: no capacitance matrix')
    unit, header = lines[starts[-1]].partition(', ')[2] or 'farads', lines[starts[-1] + 1].split()
    _require(unit in MATRIX_UNITS and header, 'oracle output: unknown unit or empty header')
    fastercap = header[0] == 'Dimension'
    _require(header[2:3] == ['x'] and header[1:2] == header[3:] and header[1].isdigit() if fastercap
             else header == [str(n + 1) for n in range(len(header))], 'oracle output: not a square matrix header')
    size, rows, held = int(header[1]) if fastercap else len(header), [], []
    width = size + (1 if fastercap else 2)
    for line in lines[starts[-1] + 2:]:
        if len(rows) == size: break
        held += line.split()  # FastCap2 may wrap a row; every row must end where a line ends
        _require(len(held) == width or (len(held) < width and not (fastercap and held)), 'oracle output: row width')
        if len(held) == width: rows, held = [*rows, held], []
    _require(len(rows) == size and all(fastercap or row[1] == str(k) for k, row in enumerate(rows, 1)), 'short matrix')
    names = [re.sub(r'^g\d+_|%.*', '', row[0]) for row in rows]
    matrix = [[float(token) * MATRIX_UNITS[unit] for token in row[width - size:]] for row in rows]
    return dict(conductors=names, matrix_f=_check_maxwell(names, matrix))
def run_bem_oracle(lst_path, *, oracle_bin=None, timeout_s=600):
    """Run an installed FasterCap or FastCap2 on a .lst file and return its checked Maxwell matrix."""
    timeout_s = _finite(timeout_s, 'timeout_s')  # None, infinity and NaN would leave the run unbounded
    binary = shutil.which(str(oracle_bin or os.environ.get('ZPDK45_PEX_ORACLE_BIN') or ''))
    if not binary: raise OracleUnavailableError('no field-solver binary: pass oracle_bin or ZPDK45_PEX_ORACLE_BIN')
    binary, lst = os.path.abspath(binary), _path(lst_path)
    legacy = 'fastcap' in Path(binary).name.lower()  # FastCap2 takes its list file as -l<name>
    command = [binary, f'-l{lst.name}'] if legacy else [binary, '-b', lst.name, '-a0.005']
    try:
        run = subprocess.run(command, cwd=lst.parent, shell=False, capture_output=True, text=True,
                             timeout=timeout_s, env=single_thread_env(extra={'DISPLAY': ''}))
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f'field solver exceeded {timeout_s} s') from error
    except OSError as error:
        raise OracleUnavailableError(f'field-solver binary cannot run: {error}') from error
    if run.returncode: raise RuntimeError(f'field solver exited {run.returncode}: {run.stderr[-400:]}')
    return parse_maxwell(run.stdout)
def check_oracle_convergence(parallel_plate_meas_f, parallel_plate_analytic_f, mesh_coarse_f, mesh_fine_f,
                             window_small_f, window_large_f, repeat_runs_f):
    """Gate a field-solver setup: plate accuracy, mesh and window convergence, single-thread repeatability."""
    meas, exact, coarse, fine, small, large = (_finite(value, 'convergence capacitance') for value in (
        parallel_plate_meas_f, parallel_plate_analytic_f, mesh_coarse_f, mesh_fine_f, window_small_f, window_large_f))
    repeats = [_finite(value, 'repeat run') for value in repeat_runs_f]
    _require(len(repeats) >= 3, 'repeat_runs_f: need at least three runs')
    spread, plate, top = max(repeats) - min(repeats), abs(meas - exact) / exact, max(repeats)
    mesh, window = abs(fine - coarse), abs(large - small)  # limits are inclusive: ulps absorb rounding on a limit
    checks = dict(plate_ok=plate <= 0.02 + 1e-15, mesh_ok=mesh <= max(1e-18, 0.01 * fine) + 4 * math.ulp(fine),
                  window_ok=window <= max(1e-18, 0.01 * large) + 4 * math.ulp(large),
                  repeat_ok=spread <= max(1e-21, 1e-6 * top) + 4 * math.ulp(top))
    return dict(checks, plate_rel_err=plate, mesh_delta_f=mesh, window_delta_f=window, repeat_spread_f=spread,
                passed=all(checks.values()), inputs=[meas, exact, coarse, fine, small, large, repeats])
def _converged(record):  # the record's own observations must reproduce it and pass every gate
    inputs = record.get('inputs') if type(record) is dict else None
    complete = type(inputs) is list and len(inputs) == 7 and type(inputs[6]) is list
    return complete and _digest(check_oracle_convergence(*inputs)) == _digest(record) and record['passed']
def _without_comments(text):
    kept, i, quoted = [], 0, False
    error = 'SPEF: unterminated comment or string'
    while i < len(text):
        char, pair = text[i], text[i:i + 2]
        if quoted and char == '\\':
            kept.append(pair.splitlines()[0])  # an escaped line break cannot start a SPEF record
            i += 2
            continue
        if not quoted and pair in ('//', '/*'):
            end = text.find('\n' if pair == '//' else '*/', i + 2)
            _require(end >= 0 or pair == '//', error)
            kept.append(' ')
            i = len(text) if end < 0 else end + (2 if pair == '/*' else 0)
            continue
        _require(not (quoted and char == '\n'), error)
        if char == '"': quoted = not quoted
        kept.append(' ' if quoted and char.splitlines() == [''] else char)
        i += 1
    _require(not quoted, error)
    return ''.join(kept)
def parse_spef_rc(spef_text, floating=()):
    """Parse an IEEE SPEF into SI values: {net: ground caps, couplings, resistors, drivers, receivers}."""
    names, units, nets, net, section, delimiter, owners, ports, listed = {}, {}, {}, None, None, ':', {}, {}, {}
    rails, pinned = [], set()  # names declared power or ground; names with a *P record
    def value(token, scale):
        _require(NUMBER.fullmatch(token) and math.isfinite(float(token) * scale),
                 f'SPEF: bad, negative or non-finite value {token!r}')
        return float(token) * scale
    def resolve(token):
        base, sep, rest = token.partition(delimiter)
        _require(not base.startswith('*') or base in names, f'SPEF: unknown name index {base}')
        return names.get(base, base) + sep + rest
    def own(token):
        node = resolve(token)
        _require(owners.setdefault(node, net['name']) == net['name'], f'SPEF: node {node} is on two nets'); return node
    for line in _without_comments(spef_text).splitlines():
        if not (tokens := line.split()): continue
        head, size, row = tokens[0], len(tokens), section if tokens[0].isdigit() else None
        if section == 'names' and re.fullmatch(r'\*\d+', head) and size == 2:
            _require(names.setdefault(head, tokens[1]) == tokens[1], f'SPEF: conflicting name index {head}')
        elif head in UNITS:
            _require(size == 3 and tokens[2].upper() in UNITS[head] and head not in units and not nets,
                     f'SPEF: unparseable, repeated or late {head}')
            units[head] = value(tokens[1], UNITS[head][tokens[2].upper()])
            _require(units[head] > 0, f'SPEF: zero {head}')
        elif head == '*DELIMITER':
            delimiter = _require(size == 2 and len(tokens[1]) == 1, 'SPEF: bad *DELIMITER') or tokens[1]
        elif head in ('*NAME_MAP', '*PORTS'):
            _require(net is None and (head != '*PORTS' or not nets), f'SPEF: {head} inside a net or late')
            section = head if head == '*PORTS' else 'names'
        elif head in ('*POWER_NETS', '*GROUND_NETS') and net is None: rails += tokens[1:]
        elif head == '*D_NET':
            _require(net is None and size == 3 and len(units) == 2, 'SPEF: *D_NET needs both units and a prior *END')
            name, section = resolve(tokens[1]), None; _require(name not in nets, f'SPEF: duplicate net {name}')
            net = nets[name] = dict(name=name, total=value(tokens[2], units['*C_UNIT']), ground=[], rows={},
                                    res=[], drivers=[], receivers=[])
        elif head in ('*CONN', '*CAP', '*RES', '*END'):
            section = _require(net is not None, f'SPEF: {head} outside a net') or head
            if head == '*END':
                summed = sum([farads for _, farads in net['ground']] + list(net['rows'].values()))  # overflow: inf
                _require(math.isclose(net['total'], summed, rel_tol=1e-4, abs_tol=1e-21),
                         f'SPEF: *D_NET total of {net["name"]} differs from its *CAP entries')
                net = section = None
        elif section == '*CONN' and head in ('*P', '*I'):
            _require(size >= 3 and tokens[2] in ('I', 'O'), 'SPEF: pin needs direction I or O')
            _require(ports.get(resolve(tokens[1])) in (None, head == '*P' and tokens[2]), 'SPEF: *PORTS conflict')
            # An output instance pin drives the net; so does an input port.
            net['drivers' if (tokens[2] == 'O') == (head == '*I') else 'receivers'].append(own(tokens[1]))
            if head == '*P': pinned.add(resolve(tokens[1]))
        elif row == '*CAP' and size == 3: net['ground'].append((own(tokens[1]), value(tokens[2], units['*C_UNIT'])))
        elif row == '*CAP' and size == 4:
            key = (resolve(tokens[1]), resolve(tokens[2]))
            net['rows'][key] = net['rows'].get(key, 0.0) + value(tokens[3], units['*C_UNIT'])
        elif row == '*RES' and size == 4: net['res'].append((*map(own, tokens[1:3]),value(tokens[3], units['*R_UNIT'])))
        elif section == '*PORTS' and size > 1:
            _require(ports.setdefault(resolve(head), tokens[1]) == tokens[1], f'SPEF: conflicting port {head}')
        else: _require((section == '*CONN' and head == '*N') or (net is None and head in HEADER),
                       f'SPEF: unsupported record {line.strip()!r}')
    _require(net is None and nets, 'SPEF: no complete *D_NET ... *END section')
    _require(ports.keys() & owners.keys() <= pinned, 'SPEF: *PORTS conflict: a declared port on a net has no *P')
    if 'ZPDK45_ROUTED' in spef_text: rails += [n for n, k in read_identity(spef_text).nets.items() if k == 'pg']
    used = {*floating, *nets, *(n.partition(delimiter)[0] for n in owners)}  # floating: even if reduced away
    _require(not used & {resolve(rail.strip('"')) for rail in rails}, 'SPEF: a net or node is declared power or ground')
    for name, item in nets.items():
        for (a, b), farads in item.pop('rows').items():
            a, b = (a, b) if owners.get(a) == name else (b, a)
            _require(owners.get(a) == name and owners.get(b) not in (None, name),
                     f'SPEF: coupling on {name} does not join it to another net')
            listed[a, b] = listed.get((a, b), 0.0) + farads
        item['couplings'] = []
    for (a, b), farads in listed.items():
        _require(math.isclose(listed.get((b, a), farads), farads, rel_tol=1e-6),
                 f'SPEF: the two records of the coupling {a} - {b} differ')
    for (a, b), farads in {**{(b, a): farads for (a, b), farads in listed.items()}, **listed}.items():
        nets[owners[a]]['couplings'].append((a, owners[b], farads))  # a coupling listed once belongs to both nets
    return nets
def coupling_moment(net, shared=False):  # shared: a side branch counts with the ohms it shares with the path
    """Return path ohms, C_c, Elmore moment M_c and centroid; each coupling counts with its ohms from the driver."""
    name, graph = net['name'], {}
    _require(len(net['drivers']) == 1 and len(net['receivers']) == 1, f'{name}: need one driver and one receiver')
    drive, receive = net['drivers'][0], net['receivers'][0]
    for a, b, ohm in (entry for entry in net['res'] if entry[0] != entry[1]):
        old = graph.setdefault(a, {}).get(b)  # parallel resistors between one node pair are merged
        if old is not None: ohm = old * ohm / (old + ohm) if old + ohm else 0.0
        graph[a][b] = graph.setdefault(b, {})[a] = ohm
    parent, dist, order, spot = {drive: None}, {drive: Fraction()}, [drive], {}  # spot: nodes at zero ohm share one
    for node in order:  # the list grows while it is walked
        for other, ohm in graph.get(node, {}).items():
            if other != parent[node]:
                _require(other not in dist, f'{name}: resistor loop; a tree is required')
                parent[other], dist[other] = node, dist[node] + Fraction(ohm)  # exact: no rounding per segment
                if not ohm: spot[other] = spot.get(node, node)
                order.append(other)
    _require(receive in dist, f'{name}: receiver is not connected to the driver')
    _require(graph.keys() <= dist.keys() and all(entry[0] in dist for entry in net['couplings'] + net['ground']),
             f'{name}: a resistor or capacitor sits on a disconnected node')
    r_line, coupled, trunk = float(dist[receive]), math.fsum(farads for _, _, farads in net['couplings']), {receive}
    for node in order[:0:-1]: trunk |= {parent[node]} if node in trunk else set()  # nodes from receiver to driver
    for node in order[1:] if shared else (): dist[node] = dist[node] if node in trunk else dist[parent[node]]
    _require(not r_line or all(dist[node] <= r_line * (1 + 1e-9) for node, _, farads in net['couplings'] if farads),
             f'{name}: a coupling is farther from the driver than the receiver, so it has no position in [0, 1]')
    moment = math.fsum(dist[node] * farads for node, _, farads in net['couplings'])
    centroid = moment / (r_line * coupled) if r_line > 0 and coupled > 0 else None
    total = math.fsum(ohm for node, links in graph.items() for other, ohm in links.items() if node < other)
    return dict(r_line_ohm=r_line, cc_f=coupled, m_c_s=moment, centroid=centroid, r_total_ohm=total, spot=spot)
def emit_spef(nets):
    """Write a ladder per net from {name: {cg, cc: {other: F}, r, x}}; x and 1 - x differ only in the coupling node."""
    lines = ['*SPEF "IEEE 1481-1998"', '*DELIMITER :', '*C_UNIT 1 FF', '*R_UNIT 1 OHM']
    taps = {name: f'{name}:{1 if item["x"] is None or item["x"] <= 0.5 else 2}' for name, item in nets.items()}
    for name, item in sorted(nets.items()):
        end, half = 0.5 if item['x'] is None else round(min(item['x'], 1 - item['x']), 12), item['cg'] * 5e14
        caps = [f'{name}_d:Z {half:.17g}', f'{name}_r:A {half:.17g}']
        caps += [f'{taps[name]} {taps[other]} {farads * 1e15:.17g}' for other, farads in sorted(item['cc'].items())]
        total = (item['cg'] + math.fsum(item['cc'].values())) * 1e15
        nodes, spans = [f'{name}_d:Z', f'{name}:1', f'{name}:2', f'{name}_r:A'], (end, 1 - 2 * end, end)
        res = [f'{k + 1} {nodes[k]} {nodes[k + 1]} {item["r"] * span:.17g}' for k, span in enumerate(spans)]
        lines += [f'*D_NET {name} {total:.17g}', '*CONN', f'*I {name}_d:Z O', f'*I {name}_r:A I', '*CAP',
                  *(f'{number} {row}' for number, row in enumerate(caps, 1)), '*RES', *res, '*END']
    return '\n'.join(lines) + '\n'
ALL_CC = 'all couplings'  # key of a net's summed coupling; a SPEF name holds no blank, so no partner can take it
def _placement(net):  # one net, one orientation; caps: {'' (ground), partner or ALL_CC: (F, position, node count)}
    groups, wired = {}, any(a != b for a, b, _ in net['res'])
    tree = coupling_moment(dict(net, couplings=[])) if wired else dict(r_line_ohm=0.0, r_total_ohm=0.0, spot={})
    for node, other, farads in [(node, '', farads) for node, farads in net['ground']] + net['couplings']:
        for key in (other, ALL_CC) if other else ('',): groups.setdefault(key, []).append((node, other, farads))
    caps = {key: (math.fsum(row[2] for row in rows),
                  coupling_moment(dict(net, couplings=rows), shared=True)['centroid'] if wired else None,
                  len({tree['spot'].get(r[0], r[0]) for r in rows if r[2] > 0})) for key, rows in groups.items()}
    ground, coupled = (caps.get(key, (0.0,))[0] for key in ('', ALL_CC))
    return dict({k: tree[k] for k in ('r_total_ohm', 'r_line_ohm')}, c_total_f=ground + coupled, c_g_f=ground,
                c_c_f=coupled, caps=caps)
def check_orientation_invariance(spef_0deg, spef_90deg, *, tolerances=None):
    """Compare the SPEF of a route with that of its 90-degree turn (same names); wired nets: 1 driver, 1 receiver."""
    tol, first, second = _tolerances(tolerances), parse_spef_rc(spef_0deg), parse_spef_rc(spef_90deg)
    floor, defects, rows = tol['cc_floor_f'], {'orientation_anisotropy'} if set(first) != set(second) else set(), {}
    def differ(a, b, k, low):  # relative to the smaller value, unless neither is above low (a farad floor, 0 for ohms)
        return not (a <= low >= b or abs(a - b) <= tol[k] * min(a, b) + 4 * math.ulp(max(a, b)) < math.inf)
    for name in sorted(set(first) & set(second)):
        a, b = rows[name] = [_placement(nets[name]) for nets in (first, second)]
        totals = (('c_total_f', 'ctot_rel', floor), ('r_total_ohm', 'r_rel', 0), ('r_line_ohm', 'r_rel', 0))
        if any(differ(a[key], b[key], limit, low) for key, limit, low in totals): defects.add('orientation_anisotropy')
        if (a['r_line_ohm'] > 0) != (b['r_line_ohm'] > 0) and min(a['c_total_f'], b['c_total_f']) > floor:
            defects.add('single_node_aggregation')  # the line resistance is gone in one direction
        for key in set(a['caps']) | set(b['caps']):
            (c0, x0, n0), (c90, x90, n90) = (side['caps'].get(key, (0.0, None, 0)) for side in (a, b))
            held = min(c0, c90) > floor  # 4 ulp, here and in differ: rounding on a limit passes, non-finite does not
            moved = held and None not in (x0, x90) and not abs(x0 - x90) <= tol['loc_abs'] + 4 * math.ulp(1.0)
            if moved or differ(c0, c90, 'cc_rel' if key else 'cg_rel', floor): defects.add('orientation_anisotropy')
            if held and min(n0, n90) == 1 < max(n0, n90) and (moved or key in ('', ALL_CC)):  # one partner: only a move
                defects.add('single_node_aggregation')
    empty = not any(min(a['c_total_f'], b['c_total_f']) > floor for a, b in rows.values())  # UNSUPPORTED: none to see
    verdict = 'FAIL' if defects else 'UNSUPPORTED' if empty else 'PASS'
    body = dict(schema_version=1, domain='digital', case_id='zprobe-pex-orientation', verdict=verdict,
                summary=f'compared SPEF for {len(rows)} nets at 0 and 90 degrees', defects=sorted(defects), nets=rows,
                metrics=dict(waveform_bytes_retained=0), consumer_gate='v60-zprobe-pex-audit-mvp',
                limit_ids=['limit.parasitic-extraction'], levers=[] if verdict == 'PASS' else ['check both extractions'],
                negative_controls=[], indistinguishable_candidates=[], next_best_probe=None,
                spef_0deg_sha256=_spef_digest(spef_0deg), spef_90deg_sha256=_spef_digest(spef_90deg))
    return validate_receipt(dict(body, sha256=_digest(body)))
def _strip(ohms, caps):  # two pads and a strip: pins at the ends, node v:1 in the middle; ohms None: no resistor
    res = [] if ohms is None else [f'1 d:Z v:1 {ohms / 2:.17g}', f'2 v:1 r:A {ohms / 2:.17g}']
    rows = [f'{number} {node} {farads * 1e15:.17g}' for number, (node, farads) in enumerate(caps.items(), 1)]
    others = [f'*D_NET {n.partition(":")[0]} 0\n*CAP\n1 {n} 0\n*END' for key in caps for n in key.split()[1:]]
    return '\n'.join(['*C_UNIT 1 FF', '*R_UNIT 1 OHM', f'*D_NET v {sum(caps.values()) * 1e15:.17g}', '*CONN',
                      '*I d:Z O', '*I r:A I', '*CAP', *rows, '*RES', *res, '*END', *others, ''])
def _effective(names, matrix, floating):  # Schur-eliminate floating conductors: {net: (C_total, {partner: C_c})}
    index, work = {name: i for i, name in enumerate(names)}, [row[:] for row in matrix]
    for name in floating:
        k = index.pop(name)
        _require(work[k][k] > 0, f'{name}: floating conductor has no capacitance')
        for i, j in itertools.product(index.values(), repeat=2):
            work[i][j] -= work[i][k] * work[k][j] / work[k][k]
    index.pop('g', None)
    return {a: (work[i][i], {b: -work[i][j] for b, j in index.items() if b != a}) for a, i in index.items()}
def _quantities(coupon, entry, floating=None):  # reference {net: {cg, cc, r, x}}; floating=[] grounds the shield
    effective = _effective(entry['conductors'], entry['matrix_f'], coupon['floating'] if floating is None else floating)
    coupled = {net: {o: c for o, c in effective[net][1].items() if o in coupon['nets']} for net in coupon['nets']}
    return {net: dict(cg=effective[net][0] - math.fsum(coupled[net].values()), r=data['r_ohm'], x=data['centroid'],
                      cc={o: c for o, c in coupled[net].items() if c > 0}) for net, data in coupon['nets'].items()}
def build_reference(matrices, *, source, stack=None, convergence=None, oracle_kind=None, binary_sha256=None):
    """Seal one Maxwell matrix per coupon and any supplied solver metadata.

    A bem-oracle reference needs a passed convergence result.
    """
    _validate_binary_sha256(binary_sha256)
    _require(source in SOURCES, f'source: expected one of {SOURCES}')
    _require(source != 'bem-oracle' or _converged(convergence), 'convergence: needs a passed convergence record')
    coupons = build_coupons(stack)
    _require(set(matrices) == set(coupons), 'matrices: need exactly one matrix per coupon')
    body = dict(kind=REFERENCE_KIND, source=source, convergence=convergence, coupons={
        name: dict(geometry_sha256=_digest(coupons[name]), conductors=list(matrices[name]['conductors']),
               matrix_f=_check_maxwell(matrices[name]['conductors'], matrices[name]['matrix_f'])) for name in coupons})
    if oracle_kind is not None:
        body['oracle_kind'] = oracle_kind
    if binary_sha256 is not None:
        body['binary_sha256'] = binary_sha256
    return dict(body, sha256=_digest(body))
def load_reference(reference, *, stack=None):
    """Verify a sealed reference (dict, canonical bytes or path) against its digest and the coupon catalog."""
    raw = None
    if not isinstance(reference, dict):
        raw = reference if isinstance(reference, bytes) else _path(reference).read_bytes()
        reference = parse_strict_json(raw, 'reference')
    _require(type(reference) is dict and 'sha256' in reference, 'reference: missing sha256')
    _require('oracle_provenance' not in reference, 'reference: unsupported oracle_provenance field (use top-level solver fields)')
    _validate_binary_sha256(reference.get('binary_sha256'))
    body = {key: item for key, item in reference.items() if key != 'sha256'}
    _require(_digest(body) == reference['sha256'], 'reference: sha256 does not match the body')
    _require(raw is None or raw.rstrip(b'\n') == canonical_json(reference)[:-1], 'reference: bytes are not canonical')
    coupons = build_coupons(stack)
    _require(body.get('kind') == REFERENCE_KIND and body.get('source') in SOURCES
             and set(body.get('coupons', ())) == set(coupons), 'reference: wrong kind, source or coupon set')
    _require(body['source'] != 'bem-oracle' or _converged(body.get('convergence')), 'reference: convergence not passed')
    for name, coupon in coupons.items():
        entry = body['coupons'][name]
        _require(entry['geometry_sha256'] == _digest(coupon), f'reference: {name} was built for other geometry')
        _require(set(entry['conductors']) == {*coupon['nets'], *coupon['floating'], 'g'},
                 f'reference: {name} conductors differ')
        _require(_check_maxwell(entry['conductors'], entry['matrix_f']) == entry['matrix_f'], f'{name}: not symmetric')
    return reference
def fixture_reference(stack=None):
    """Invented, well-formed matrices that exercise the scorer. They are not field-solver results."""
    matrices = {}
    for name, coupon in build_coupons(stack).items():
        conductors = [*coupon['nets'], *coupon['floating'], 'g']
        eps, ground = 8.8541878128e-21 * coupon['profile'][-1][2], len(conductors) - 1  # F per nm
        matrix = [[0.0] * len(conductors) for _ in conductors]
        for (i, a), (j, b) in itertools.combinations(enumerate(conductors), 2):
            run = sum(max(box[4] - box[1], box[5] - box[2]) for box in coupon['boxes'] if box[0] == a)
            weight = 0.15 if coupon['floating'] and 's' not in (a, b) else 1.0
            farads = eps * (2.0 * run if j == ground else weight * coupon['overlap_nm'])
            matrix[i][j] = matrix[j][i] = -farads
            for k in (i, j): matrix[k][k] += farads * (1.05 if j == ground else 1.0)  # a little goes to infinity
        matrices[name] = dict(conductors=conductors, matrix_f=matrix)
    return build_reference(matrices, source='synthetic-fixture', stack=stack)
def _tolerances(overrides):
    overrides = overrides or {}
    for key, limit in overrides.items():
        _require(key in TOLERANCES and _finite(limit, f'tolerances.{key}') <= TOLERANCES[key],
                 f'tolerances.{key}: unknown key or looser than the default')
    return {**TOLERANCES, **{key: float(limit) for key, limit in overrides.items()}}
def _signal_taps(parsed, names, matrix, floating, signals):  # {net: [(node, signal partner, F)]} after reduction
    taps = {net: parsed[net]['couplings'] for net in signals if net in parsed}
    for k, shield in enumerate(floating):
        caps, links = parsed[shield]['ground'] + parsed[shield]['couplings'], [{*r[:2]} for r in parsed[shield]['res']]
        reached = {entry[0] for entry in caps[:1]}
        for _ in links: reached.update(*(link for link in links if link & reached))
        _require(all(entry[0] in reached for entry in caps), f'{shield}: floating conductor is not connected')
        diagonal, partners = _effective(names, matrix, floating[:k])[shield]
        for net, rows in taps.items():
            taps[net] = [row for row in rows if row[1] != shield] + [
                (node, other, farads * share / diagonal) for node, via, farads in rows if via == shield
                for other, share in partners.items() if other != net]
    return {net: [row for row in rows if row[1] in signals] for net, rows in taps.items()}
def score_spef(coupon, entry, spef_text, tolerances=None):
    """Compare one extractor SPEF of one coupon with its reference matrix; return defect slugs and errors."""
    tol, parsed = _tolerances(tolerances), parse_spef_rc(spef_text, coupon['floating'])
    defects, rows, errors = set(), {}, dict(ctot=0.0, cc=0.0, loc=0.0)
    if set(parsed) - set(coupon['nets']) - set(coupon['floating']): defects.add('unexpected_net')
    if set(coupon['nets']) - set(parsed): defects.add('missing_net')
    names, matrix = list(parsed), [[0.0] * len(parsed) for _ in parsed]
    for i, name in enumerate(names):
        matrix[i][i] = math.fsum([c for _, c in parsed[name]['ground']] + [c for *_, c in parsed[name]['couplings']])
        for _, other, farads in parsed[name]['couplings']: matrix[i][names.index(other)] -= farads
    # A floating conductor that the extractor kept as a net is reduced here, for each tap as for the matrix.
    floating, floor, family = [n for n in coupon['floating'] if n in names], tol['cc_floor_f'], coupon['family']
    _require(not any(parsed[n]['drivers'] for n in floating), 'SPEF: a floating conductor has a driver')
    effective, taps = _effective(names, matrix, floating), _signal_taps(parsed, names, matrix, floating, coupon['nets'])
    for net, ref in _quantities(coupon, entry).items():
        if net not in parsed: continue
        ref_cc, caps = math.fsum(ref['cc'].values()), parsed[net]['ground'] + parsed[net]['couplings']
        moment = coupling_moment(dict(parsed[net], couplings=taps[net], ground=caps))  # all cap nodes must connect
        ref_total, total = ref['cg'] + ref_cc, effective[net][0]
        cc = math.fsum(effective[net][1].get(other, 0.0) for other in coupon['nets'])
        ctot_err = abs(total - ref_total) / ref_total
        dropped = ref_cc > 0 and cc <= 0  # a loss and a position count even when the reference is below the floor
        cc_err = abs(cc - ref_cc) / ref_cc if ref_cc > floor or cc < ref_cc else float(cc > floor)
        located = ref['x'] is not None and ref_cc > 0 and moment['cc_f'] > 0
        loc_err = abs(moment['centroid'] - ref['x']) if located and moment['centroid'] is not None else 0.0
        results = (total, cc, moment['r_line_ohm'], moment['m_c_s'], ctot_err, cc_err, loc_err)
        _require(all(map(math.isfinite, results)), 'SPEF: non-finite result')
        found = {
            'total_cap_error': ctot_err > tol['ctot_rel'],
            'mutual_c_drop': cc < ref_cc * (1 - tol['cc_rel']),
            'coupling_cap_error': ref_cc > floor and cc > ref_cc * (1 + tol['cc_rel']),
            'spurious_coupling': ref_cc <= floor < cc,
            'ground_cap_error': ref['cg'] > floor and abs(total - cc - ref['cg']) / ref['cg'] > tol['cg_rel'],
            'resistance_error': abs(moment['r_line_ohm'] - ref['r']) / ref['r'] > tol['r_rel']
            or (located and moment['centroid'] is None),
            'openrcx_cross_cc_zero': family == 'finite_orthogonal_crossing' and dropped and ctot_err <= tol['ctot_rel'],
            'openrcx_diagmodel_overcap': family == 'interlayer_parallel'
            and total > ref_total * (1 + tol['diag_overcap']),
            'floating_shield_misreduced': family == 'floating_shield'
            and (cc_err > tol['cc_rel'] or ctot_err > tol['ctot_rel']),
            'coupling_location_shift': loc_err > tol['loc_abs']}
        defects.update(slug for slug, present in found.items() if present)
        errors = dict(ctot=max(errors['ctot'], ctot_err), cc=max(errors['cc'], cc_err), loc=max(errors['loc'], loc_err))
        rows[net] = dict(c_total_f=total, c_g_f=total - cc, c_c_f=cc, r_ohm=moment['r_line_ohm'],
                         centroid=moment['centroid'], m_c_s=moment['m_c_s'])
    return dict(defects=sorted(defects), passed=not defects, errors=errors, nets=rows)
def _score_all(coupons, reference, spefs, tol):
    _require(set(spefs) <= set(coupons), f'unknown coupon ids: {sorted(set(spefs) - set(coupons))}')
    scores, digests = {}, {}
    for name, coupon in coupons.items():
        if name not in spefs:
            scores[name] = dict(defects=['missing_spef'], passed=False, errors=None)
            continue
        text = spefs[name]
        digests[name] = _spef_digest(text)
        try:
            scores[name] = score_spef(coupon, reference['coupons'][name], text, tol)
        except (ValueError, ArithmeticError):
            scores[name] = dict(defects=['spef_rejected'], passed=False, errors=None)
    return scores, dict(sorted(digests.items()))
FAULTS = {'mutual_c_drop': 'interlayer_parallel', 'coupling_location_shift': 'interlayer_parallel',
          'openrcx_cross_cc_zero': 'finite_orthogonal_crossing', 'openrcx_diagmodel_overcap': 'interlayer_parallel',
          'floating_shield_misreduced': 'floating_shield'}
def _inject(fault, coupon, entry):  # the net quantities of a SPEF that carries one extraction fault
    shield = fault == 'floating_shield_misreduced'  # tied to ground, not reduced: its coupling becomes ground charge
    nets = _quantities(coupon, entry, floating=[] if shield else None)
    grounded = _effective(entry['conductors'], entry['matrix_f'], [])
    for net, item in nets.items():
        coupled = math.fsum(item['cc'].values())
        if shield: item['cg'] = grounded[net][0] - coupled
        elif fault == 'mutual_c_drop': item['cc'] = {}
        elif fault == 'openrcx_cross_cc_zero': item.update(cg=item['cg'] + coupled, cc={})
        elif fault == 'openrcx_diagmodel_overcap': item['cg'] += 0.2 * (item['cg'] + coupled)
        elif net == 'v': item['x'] = 1 - item['x']
    return nets
def run_defect_controls(stack=None, tolerances=None):
    """Inject seven extraction faults and two guard faults into the fixtures; a crash never counts as detection."""
    tol = _tolerances(tolerances)
    def defect(fault):
        coupons, reference = build_coupons(stack), fixture_reference(stack)
        clean = {name: emit_spef(_quantities(c, reference['coupons'][name])) for name, c in coupons.items()}
        scores, _ = _score_all(coupons, reference, clean, tol)
        false_positives = sum(not row['passed'] for row in scores.values())
        detail, found = {'clean_false_positives': false_positives}, True
        for split in SPLITS:
            name = f'{FAULTS[fault]}.{split}'
            entry = reference['coupons'][name]
            before, after = (score_spef(coupons[name], entry, text, tol)
                             for text in (clean[name], emit_spef(_inject(fault, coupons[name], entry))))
            found = found and fault in after['defects']
            detail[split] = dict(defects=after['defects'], before=before['nets'], after=after['nets'])
        return fault if found else 'not detected', found and not false_positives, detail
    def tampered():
        raw = canonical_json(fixture_reference(stack))
        load_reference(raw, stack=stack)  # the untouched bytes must be accepted
        at = raw.index(b'"matrix_f":[[') + len(b'"matrix_f":[[')
        try:
            load_reference(raw[:at] + (b'3' if raw[at:at + 1] == b'2' else b'2') + raw[at + 1:], stack=stack)
        except ValueError as error:
            return 'REJECTED' if 'sha256' in str(error) else f'other error: {error}', 'sha256' in str(error), {}
        return 'ACCEPTED', False, {}
    def no_oracle():
        try: run_bem_oracle('absent.lst', oracle_bin=os.devnull + '/no-field-solver')
        except OracleUnavailableError: return 'UNSUPPORTED', True, {}
        return 'PASS', False, {}
    def turned(fault):  # invented strip SPEFs stand for the two orientations; no extractor runs here
        coupons, reference, clean, injected = build_coupons(stack), fixture_reference(stack), [], {}
        for split, name in zip(SPLITS, (f'isolated_wire.{split}' for split in SPLITS)):
            wire = _quantities(coupons[name], reference['coupons'][name])['a']; r, c = wire['r'], wire['cg']
            middle, ends = _strip(r, {'v:1': c}), _strip(r, {'d:Z': c / 2, 'r:A': c / 2})
            end, lumped = _strip(r, {'d:Z': c}), _strip(None, {'v:1': c})
            pair, merged = (_strip(r, {f'{x} a:1': c / 2, f'{y} b:1': c / 2}) for x, y in (('d:Z', 'r:A'), ['v:1'] * 2))
            clean += [(text, text) for text in (middle, ends, pair, lumped)]  # lumped twice: nothing was lost
            injected[split] = [(middle, end)] if fault == 'orientation_anisotropy' else [
                (ends, end), (ends, lumped), (ends, middle), (pair, merged)]  # the last two keep the net's first moment
        clean += [(emit_spef(_quantities(item, reference['coupons'][key])),) * 2 for key, item in coupons.items()]
        wrong = sum(bool(check_orientation_invariance(*pair, tolerances=tol)['defects']) for pair in clean)
        detail = {split: [check_orientation_invariance(*pair, tolerances=tol)['defects'] for pair in pairs]
                  for split, pairs in injected.items()}
        found = all(fault in defects for rows in detail.values() for defects in rows)
        return fault if found else 'not detected', found and not wrong, dict(detail, clean_false_positives=wrong)
    def attempt(control_id, expected, measure):
        try: (observed, passed, detail), measured = measure(), True
        except Exception as error:  # recorded as a failed, unmeasured control
            observed, passed, detail, measured = f'error: {type(error).__name__}: {error}', False, {}, False
        return dict(control_id=control_id, expected=expected, observed=observed, passed=passed, measured=measured,
                    detail=detail)
    return [*(attempt(fault, fault, lambda fault=fault: defect(fault)) for fault in FAULTS),
            attempt('tampered_reference_rejected', 'REJECTED', tampered),
            attempt('missing_oracle_unsupported', 'UNSUPPORTED', no_oracle),
            *(attempt(f, f, lambda f=f: turned(f)) for f in ('orientation_anisotropy', 'single_node_aggregation'))]
def score_extractors(reference_bundle, native_spefs, openrcx_shadow_spefs=None, *, tolerances=None, stack=None):
    """Return a sealed receipt for {coupon_id: SPEF}; the verdict judges native and the controls, not the shadow."""
    tol, controls = _tolerances(tolerances), run_defect_controls(stack, tolerances)
    native, shadow, source, reference = {}, None, 'none', {}
    native_digests, shadow_digests = {}, {}
    if reference_bundle is not None:
        reference, coupons = load_reference(reference_bundle, stack=stack), build_coupons(stack)
        source = reference['source']
        native, native_digests = _score_all(coupons, reference, native_spefs, tol)
        if openrcx_shadow_spefs is not None:
            shadow, shadow_digests = _score_all(coupons, reference, openrcx_shadow_spefs, tol)
    passed, verdict, levers = sum(row['passed'] for row in native.values()), 'PASS', []
    if passed != len(native): verdict, levers = 'FAIL', ['correct the extractor for the coupons in findings.native']
    elif not (controls and all(c['passed'] for c in controls)): verdict, levers = 'FAIL', ['repair the scorer controls']
    elif source != 'bem-oracle': verdict, levers = 'UNSUPPORTED', ['solve the coupons with a 3D field solver']
    metrics = dict(waveform_bytes_retained=0, controls_total=len(controls), shadow_scored=int(shadow is not None),
                   **{f'controls_{key}': sum(c[key] for c in controls) for key in ('passed', 'measured')})
    for label, results in (('', native), ('shadow_', shadow or {})):
        for split in SPLITS:
            rows = [row for name, row in results.items() if name.endswith('.' + split)]
            metrics[f'{label}{split}_total'] = len(rows)
            metrics[f'{label}{split}_pass_count'] = sum(row['passed'] for row in rows)
            for key, metric in (('ctot', 'ctot_rel_err'), ('cc', 'cc_rel_err'), ('loc', 'loc_centroid_err')):
                worst = max((row['errors'][key] for row in rows if row['errors']), default=0.0)
                metrics[f'{label}{split}_max_{metric}'] = worst
                if not label: metrics[f'native_max_{metric}'] = max(worst, metrics.get(f'native_max_{metric}', 0.0))
    metrics.update({f'{label}_defect_count': sum(len(row['defects']) for row in results.values())
                    for label, results in (('native', native), ('shadow', shadow or {}))},
                   native_unscored_count=sum(row['errors'] is None for row in native.values()),
                   combined_pass=int(bool(native) and passed == len(native)))
    seen = 'not scored' if shadow is None else f'passes {sum(row["passed"] for row in shadow.values())}'
    findings = {label: {name: row['defects'] for name, row in results.items() if row['defects']}
                for label, results in (('native', native), ('openrcx_shadow', shadow or {}))}
    oracle_provenance = dict(source=source, binary_sha256=reference.get('binary_sha256'),
                             oracle_kind=reference.get('oracle_kind'))
    body = dict(schema_version=1, domain='digital', case_id='zprobe-pex-audit', verdict=verdict, levers=levers,
                summary=f'native SPEF passes {passed} of {len(native)} coupons ({source}); OpenRCX shadow {seen}',
                consumer_gate='v60-zprobe-pex-audit-mvp', metrics=metrics, findings=findings, tolerances=tol,
                limit_ids=['limit.parasitic-extraction', 'limit.version-22-standalone-openrcx-rules-limits'],
                negative_controls=[{k: c[k] for k in ('control_id', 'expected', 'observed', 'passed')}
                                   for c in controls], indistinguishable_candidates=[], next_best_probe=None,
                reference_source=source, reference_sha256=reference.get('sha256'),
                oracle_provenance=oracle_provenance, native_spef_sha256=native_digests, shadow_spef_sha256=shadow_digests,
                control_measured={c['control_id']: c['measured'] for c in controls})
    return validate_receipt(dict(body, sha256=_digest(body)))
