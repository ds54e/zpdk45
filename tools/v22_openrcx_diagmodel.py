# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Capture and verify diagnostic OpenRCX 2.0 DIAGMODEL ON correlation.

Capture publishes the measured receipt even on a correlation failure. Exit
codes are 0 for qualification, 1 for a measured gate failure and 2 for refusal
or a tool failure. Verify checks the seal and recomputes the verdict.
"""

import sys
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache, partial
from hashlib import sha256
import json
from math import fsum, isclose, isfinite
import os
import re
import subprocess
from tempfile import TemporaryDirectory

from checks.common import job_budget, single_thread_env
from env.lock import load_lock
from tools import v22_openrcx_rules as base
from tools.v15_release_closure import _json as strict_json
from tools.v22_sram_tile_invariance import read_file, receipt_directory, stage_output, write_private_file

MANIFEST = 'openrcx-diagmodel.manifest.json'
RECEIPT = 'receipt.json'
RULES = 'openrcx-diagmodel.rules'
CORNER_RULES = {'typ': RULES, 'min': 'openrcx-diagmodel.min.rules', 'max': 'openrcx-diagmodel.max.rules'}
RECEIPT_FILES = {*CORNER_RULES.values(), MANIFEST, RECEIPT}
OFF_HEADER = b'DIAGMODEL OFF\n'
ON_HEADER = b'DIAGMODEL ON\n'
CORRELATION_LIMIT = 10.0
MUTUAL_LIMIT = 2.0
OFF_CONTROL_LIMIT = -14.0
# Resolve changes larger than OpenROAD's six-significant-digit SPEF output.
SENSITIVITY_REL = 2e-5
SENSITIVITY_F = 1e-21
FILE_LIMIT = 4 * 1024 * 1024
DIAG_SWEEP_SHARDS = 4
LIVE_CONTROLS = ('corrupted_diagunder_live', 'diagmodel_off_regression_control')
HARDENING_PROBES = {'symlink', 'existing_output', 'world_writable_parent', 'non_private_file',
                    'hardlink', 'invalid_utf8', 'duplicate_key', 'nonfinite'}

# Minimum-width parallel coupons responsive to DIAGUNDER in the pinned binary.
_CORNER_PAIRS = frozenset({
    'm1_m2_0p', 'm1_m2_1p', 'm1_m3_0p', 'm1_m3_1p', 'm2_m3_0p', 'm2_m3_1p', 'm2_m4_0p',
})
EXPECTED_RESPONSIVE = {
    'typ': _CORNER_PAIRS | {
        'm3_m4_0p', 'm3_m5_0p', 'm4_m5_0p', 'm4_m5_1p', 'm4_m6_0p', 'm4_m6_1p', 'm5_m6_0p', 'm5_m6_1p',
        'm5_m7_0p', 'm6_m7_0p', 'm6_m8_0p', 'm7_m8_0p', 'm7_m8_1p', 'm7_m9_0p', 'm8_m9_0p', 'm8_m10_0p',
        'm9_m10_0p', 'm9_m10_1p',
    },
    'min': _CORNER_PAIRS,
    'max': _CORNER_PAIRS,
}


@dataclass(frozen=True)
class CrossSection:
    lower: int
    upper: int
    lower_width: float
    upper_width: float
    offset: float  # Centerline displacement in nm.


def _json_bytes(record):
    return (json.dumps(record, sort_keys=True, indent=2, allow_nan=False) + '\n').encode('utf-8')


def _digest(data):
    return sha256(data).hexdigest()


def _pitch(tech, lower, upper, lower_width, upper_width):
    return max(lower_width + tech.metals[lower - 1].gaps[0], upper_width + tech.metals[upper - 1].gaps[0])


def _sections(tech):
    cutoff = base.ISOLATED_UM * base.NM_PER_UM
    for lower, metal in enumerate(tech.metals[:-1], 1):
        for upper in range(lower + 1, len(tech.metals) + 1):
            upper_width = tech.metals[upper - 1].widths[0]
            for width in metal.widths:
                pitch = _pitch(tech, lower, upper, width, upper_width)
                yield tuple(CrossSection(lower, upper, width, upper_width, offset)
                            for offset in (0, pitch, 2 * pitch, 5 * pitch, cutoff))


@lru_cache(maxsize=4096)
def _field(tech, section, resolution):
    from generators.pex.field_solver import Rectangle, graded_axis, solve

    low, high = (tech.metals[level - 1] for level in (section.lower, section.upper))
    widths = section.lower_width, section.upper_width
    wires = zip((low, high), widths, (0, section.offset), strict=True)
    rectangles = [Rectangle(f'n{i}', center - width / 2, metal.bottom, center + width / 2, metal.top)
                  for i, (metal, width, center) in enumerate(wires)]
    bottom = tech.bands[0][0]
    features = (*widths, low.top - low.bottom, high.top - high.bottom, high.bottom - low.top, low.bottom - bottom)
    # Open top and sides, with the continued dielectric from the upper wire level.
    # Extent and grading follow the shipped open-section mesh policy.
    distance = 32 * max(high.top - bottom, *features, section.offset)
    top = high.top + distance
    bands = []
    for start, stop, eps in tech.bands:
        if start >= high.top:
            break
        if bands and bands[-1][2] == eps:
            start = bands.pop()[0]
        bands.append((start, min(stop, high.top), eps))
    bands[-1] = (bands[-1][0], top, bands[-1][2])
    xs = [x for rect in rectangles for x in (rect.left, rect.right)]
    ys = [y for rect in rectangles for y in (rect.bottom, rect.top)] + [z for a, b, _ in bands for z in (a, b)]
    step = min(*features, *(b - a for a, b, _ in bands)) / resolution
    growth = 1 + 2 / resolution
    solution = solve(graded_axis([min(xs) - distance, *xs, max(xs) + distance], step, growth),
                     graded_axis(ys, step, growth), rectangles, bands, {'bottom': 'ground'})
    ground, first, second = map(solution.terminals.index, ('ground', 'n0', 'n1'))
    matrix = solution.matrix_F_per_m
    mutual = -float(matrix[first, second])
    if mutual <= 0 or not isclose(mutual, -float(matrix[second, first]), rel_tol=1e-6):
        raise ValueError(f'Invalid reciprocal FVM coupling for {section}')
    caps = tuple(base.Capacitance(-float(matrix[i, ground]), mutual) for i in (first, second))
    if any(cap.ground <= 0 or not isclose(cap.total, matrix[i, i], rel_tol=1e-8)
           for i, cap in zip((first, second), caps, strict=True)):
        raise ValueError(f'Invalid Gauss-law capacitance for {section}')
    return caps


def _qualify_capacitance(tech, section):
    coarse = _field(tech, section, 12)
    for resolution in (18, 26, 36, 48, 64):
        refined = _field(tech, section, resolution)
        delta = max(base._cap_delta(a, b) for a, b in zip(coarse, refined, strict=True))
        if delta <= base.MAX_MESH_DELTA:
            return refined[0], delta
        coarse = refined
    raise ValueError(f'DIAGUNDER mesh convergence exceeded for {section}: {delta:.9g}%')


def _qualify_section(tech, section):
    cap, delta = _qualify_capacitance(tech, section)
    return cap.mutual, delta


def solve_diag_sweep_shard(tech, shard_index, shard_count=DIAG_SWEEP_SHARDS):
    if not 0 <= shard_index < shard_count:
        raise ValueError('Invalid diagonal sweep shard index')
    return _diagonal_sweep(tech, shard_index=shard_index, shard_count=shard_count)


def _diagonal_sweep(tech, *, shard_index=None, shard_count=DIAG_SWEEP_SHARDS):
    with base._sweep_store() as store:
        if store is None and shard_index is None:
            return _diagonal_sweep_local(tech)
        series = tuple(_sections(tech))
        samples = tuple(section for row in series for section in row)
        qualify = partial(_qualify_capacitance, tech)
        if store is None:
            samples = samples[shard_index::shard_count]
            caps, delta = base._sweep_values(samples, list(map(qualify, samples)))
        else:
            caps, delta = base._cooperative_sweep(store, 'diag', tech, samples, qualify, shard_count,
                                                  shard_index=shard_index, extra_paths=(Path(__file__),))
    values = {section: cap.mutual for section, cap in caps.items()}
    if shard_index is None:
        _check_sweep_decay(series, values)
    return values, delta


@lru_cache(maxsize=1)
def _diagonal_sweep_local(tech):
    series = tuple(_sections(tech))
    samples = tuple(section for row in series for section in row)
    qualify = partial(_qualify_section, tech)
    slots = min(5, job_budget() - 1)
    if slots < 2:
        solved = list(map(qualify, samples))
    else:
        with ProcessPoolExecutor(max_workers=slots) as pool:
            solved = list(pool.map(qualify, samples, chunksize=4))
    values = {section: cap for section, (cap, _) in zip(samples, solved, strict=True)}
    _check_sweep_decay(series, values)
    return values, max(delta for _, delta in solved)


def _check_sweep_decay(series, values):
    for row in series:
        _require_decay(tuple(values[section] for section in row))


def _require_decay(values):
    if not values or not all(isfinite(c) and c >= 0 for c in values) or any(
            a <= b for a, b in zip(values, values[1:])):
        raise ValueError('DIAGUNDER capacitance must strictly decrease with offset')


def _table_distance(section):
    # OpenRCX looks up the projected edge separation. Its zero row is also
    # the only available slot for aligned projections in DIAGMODEL ON.
    if section.offset in (0, base.ISOLATED_UM * base.NM_PER_UM):
        return section.offset / base.NM_PER_UM
    return (section.offset - (section.lower_width + section.upper_width) / 2) / base.NM_PER_UM


def _add_diagonal(off, tech, factors, values):
    if off.count(OFF_HEADER) != 1:
        raise ValueError('Expected exactly one DIAGMODEL OFF header')
    by_layer = defaultdict(list)
    scale = float(factors.interconnect_c_multiplier) * base.FF_PER_NM_PER_F_PER_M
    for row in _sections(tech):
        first = row[0]
        lines = by_layer[first.lower]
        metal = tech.metals[first.lower - 1]
        if first.lower_width == metal.widths[0]:
            if first.upper == first.lower + 1:
                lines.append(f'Metal {first.lower} DIAGUNDER')
                lines.append(f'WIDTH Table {len(metal.widths)} entries: ' + base._numeric_row(
                    *(width / base.NM_PER_UM for width in metal.widths)))
            lines.append(f'Metal {first.lower} DIAGUNDER {first.upper}')
        lines.append(f'DIST count {len(row)} width {base._numeric_row(first.lower_width / base.NM_PER_UM)}')
        lines.extend(base._numeric_row(_table_distance(section), 0, values[section] * scale, 0) for section in row)
        lines.append('END DIST')
    data = off.replace(OFF_HEADER, ON_HEADER, 1)
    # The binary reads DIAGUNDER after UNDER1 and before OVERUNDER for each metal.
    for level, lines in by_layer.items():
        following = 'Metal 2 RESOVER\n' if level == 1 else f'Metal {level} OVERUNDER\n'
        marker = ('\n' + following).encode('ascii')
        if data.count(marker) != 1:
            raise ValueError(f'Cannot place DIAGUNDER tables for metal{level}')
        diagonal = ('\n' + '\n'.join(lines) + '\n').encode('ascii')
        data = data.replace(marker, diagonal + marker[1:], 1)
    return data


def _triple_diagunder(data):
    # Change only the diagonal coefficient in each DIST sample.
    diagonal = False
    output = []
    for line in data.splitlines(keepends=True):
        fields = line.split()
        if fields and fields[0] in (b'Metal', b'VIARES'):
            diagonal = fields[0] == b'Metal' and fields[2] == b'DIAGUNDER'
        if diagonal and len(fields) == 4 and fields[0] != b'Metal':
            distance, cc, diag, res = fields
            line = b' '.join((distance, cc, base._numeric_row(3 * float(diag)).encode('ascii'), res)) + b'\n'
        output.append(line)
    return b''.join(output)


def _models(raw, tech, corner, sweeps):
    (plane, plane_delta), (diagonal, diag_delta) = sweeps
    factors = base._corner(raw, corner)
    off = base._format_rules(tech, corner, factors, plane)
    data = _add_diagonal(off, tech, factors, diagonal)
    manifest = dict(schema_version=1, corner=corner, openrcx_rules_sha256=_digest(data),
                    diagunder_mesh_convergence_max_pct=diag_delta, base_mesh_convergence_max_pct=plane_delta,
                    **{f'{name}_sha256': _digest(value) for name, value in raw.items()})
    return off, data, manifest


def _sweeps(tech):
    return base._qualified_sweep(tech), _diagonal_sweep(tech)


def _tools_prefix(value):
    return Path(value or os.environ.get('TOOLS_PREFIX') or Path(sys.executable).parent.parent).resolve()


def _openroad(app, args, work):
    env = single_thread_env(extra={'LC_ALL': 'C', 'PYTHONDONTWRITEBYTECODE': '1'})
    process = subprocess.run([app, *args], cwd=work, env=env, encoding='utf-8', capture_output=True, timeout=120)
    log = process.stdout + process.stderr
    if process.returncode or re.search(r'(?im)^\s*(?:\[\s*)?(?:warning|error)\b', log):
        raise ValueError(f'OpenROAD refused the extraction:\n{log.strip()}')
    return process.stdout


def _pinned_openroad(prefix, work):
    app = base._tool(prefix, 'openroad')
    pin, = (tool['components']['openroad']['version'] for tool in load_lock() if tool['name'] == 'openroad')
    version = _openroad(app, ['-version'], work).strip()
    if version != pin:
        raise ValueError(f'Expected pinned OpenROAD {pin}, got {version}')
    return app, version


@dataclass(frozen=True)
class Coupon:
    geometry: base.Coupon
    context: str
    section: CrossSection | None = None
    pitch_multiple: int | None = None

    @property
    def name(self):
        return self.geometry.name

    @property
    def routes(self):
        return self.geometry.routes


def _coupons(tech, corner):
    for metal, layer in enumerate(tech.metals, 1):
        width, gap = layer.widths[0], layer.gaps[0]
        wire = base.Run(metal, width, 0, 128 * width, tech.grid, tech.grid)
        yield Coupon(base.Coupon(f'm{metal}_isolated', ((wire,),)), 'isolated')
        same = replace(wire, gap=gap)
        yield Coupon(base.Coupon(f'm{metal}_same', ((same,), (replace(same, y=width + gap),))), 'same_layer')
    yield from (Coupon(coupon, 'via') for coupon in base._via_coupons(tech, minimum_width=True))
    count = len(tech.metals)
    pairs = ([(lower, lower + delta) for delta in (1, 2) for lower in range(1, count - delta + 1)] + [(1, 4)]
             if corner == 'typ' else [(1, 2), (2, 3), (1, 3), (2, 4)])
    for lower, upper in pairs:
        a, b = (tech.metals[layer - 1].widths[0] for layer in (lower, upper))
        pitch = _pitch(tech, lower, upper, a, b)
        end = 128 * max(a, b)
        for offset in (0, 1, 2):
            section = CrossSection(lower, upper, a, b, offset * pitch)
            routes = tuple((base.Run(layer, width, 0, end, tech.grid, tech.grid, y=y),)
                           for layer, width, y in ((lower, a, 0), (upper, b, section.offset)))
            yield Coupon(base.Coupon(f'm{lower}_m{upper}_{offset}p', routes), 'inter_layer', section, offset)


def _diagnostic_coupons(tech):
    lower, upper = tech.metals[:2]
    a, b = lower.widths[0], upper.widths[0]
    end = 128 * max(a, b)
    first = base.Run(1, a, 0, end, tech.grid, tech.grid)
    second = replace(first, level=2, width=b)
    for offset in (45, 50, 55, 60, 65, 70, 75, 80):
        section = CrossSection(1, 2, a, b, offset)
        routes = ((first,), (replace(second, y=offset),))
        yield Coupon(base.Coupon(f'm1_m2_offset_{offset}nm', routes), 'offset_scan', section)
    width = upper.widths[1]
    section = CrossSection(1, 2, a, width, 0)
    routes = ((first,), (replace(second, width=width),))
    yield Coupon(base.Coupon('m1_m2_wider_upper', routes), 'wider_upper', section)
    routes = ((replace(first, y=end / 2),), (replace(second, y=end / 2),))
    yield Coupon(base.Coupon('m1_m2_crossing', routes), 'crossing')


def _fixtures(tech, coupons, work):
    dbu = tech.dbu_per_nm
    units = dbu * base.NM_PER_UM
    extent = max(run.right for coupon in coupons for route in coupon.routes for run in route)
    spacing = round((extent + 2 * base.ISOLATED_UM * base.NM_PER_UM) * dbu)
    pins, nets, neighbors = [], [], {}
    for index, coupon in enumerate(coupons, 1):
        origin = index * spacing
        entries = tuple(f'{coupon.name}_n{i}' for i in range(len(coupon.routes)))
        first_horizontal = coupon.context == 'via' or coupon.routes[0][0].level % 2 == 1
        for net, route in zip(entries, coupon.routes, strict=True):
            neighbors[net] = set(entries) - {net}
            first, last = route[0], route[-1]
            horizontal = first_horizontal ^ (coupon.context == 'crossing' and net == entries[1])

            def point(x, y):
                along, across = origin + round(x * dbu), origin + round(y * dbu)
                return (along, across) if horizontal else (across, along)

            a, z = point(first.left, first.y), point(last.right, last.y)
            lower, upper = (tech.metals[run.level - 1].name for run in (first, last))
            for port, mode, run, layer, xy in (('a', 'INPUT', first, lower, a), ('z', 'OUTPUT', last, upper, z)):
                half = round(run.width * dbu / 4)
                box = f'( {-half} {-half} ) ( {half} {half} )'
                pins.append(f'- {net}_{port} + NET {net} + DIRECTION {mode} + USE SIGNAL + PORT + LAYER {layer}'
                            f' {box}\n  + PLACED ( {xy[0]} {xy[1]} ) N ;')
            ea, ez = (round(value * dbu) for value in (first.left_pad, last.right_pad))
            routing = f'{lower} ( {a[0]} {a[1]} {ea} )'
            if len(route) == 2:
                alias = tech.vias[first.level - 1].name.upper() + '_H'
                low_pad, high_pad = (round(value * dbu) for value in (first.right_pad, last.left_pad))
                routing += f' ( {origin} {origin} {low_pad} ) {alias} NEW {upper} ( {origin} {origin} {high_pad} )'
            nets.append(f'- {net} ( PIN {net}_a ) ( PIN {net}_z ) + ROUTED {routing} ( {z[0]} {z[1]} {ez} ) ;')
    bound = (len(coupons) + 1) * spacing
    design = ['VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', 'DESIGN correlation ;',
              f'UNITS DISTANCE MICRONS {units} ;', f'DIEAREA ( 0 0 ) ( {bound} {bound} ) ;',
              f'PINS {len(pins)} ;', *pins, 'END PINS', f'NETS {len(nets)} ;', *nets, 'END NETS', 'END DESIGN']
    (work / 'zpdk45.tech.lef').write_text(base.generate_tech_lef(), encoding='ascii')
    (work / 'correlation.def').write_text('\n'.join(design) + '\n', encoding='ascii')
    return neighbors


def _read_live_spef(text, neighbors):
    from checks.digital.paths.physical import read_spef

    aliases, mutual = {}, defaultdict(dict)
    ports = {f'{net}_{suffix}': net for net in neighbors for suffix in ('a', 'z')}
    net, delimiter, in_cap, in_names = None, None, False, False
    flattened = []

    def node(raw):
        name, sep, index = raw.partition(delimiter)
        resolved = aliases.get(name, name)
        return resolved + sep + index, ports.get(resolved, resolved)

    for line in text.splitlines():
        fields = line.split()
        if fields and fields[0].startswith('*'):
            if fields[0] == '*DELIMITER':
                _, delimiter = fields
            elif fields[0] == '*NAME_MAP':
                in_names = True
            elif in_names and re.fullmatch(r'\*\d+', fields[0]):
                alias, name = fields
                if alias in aliases:
                    raise ValueError(f'Duplicate SPEF name: {alias}')
                aliases[alias] = name
            else:
                in_names = False
                in_cap = fields[0] == '*CAP'
                if fields[0] == '*D_NET':
                    if delimiter is None:
                        raise ValueError('Missing SPEF node delimiter')
                    _, net = node(fields[1])
        elif in_cap and len(fields) == 4:
            index, left, right, value = fields
            a, owner_a = node(left)
            b, owner_b = node(right)
            if net not in neighbors or net not in (owner_a, owner_b) or owner_b not in neighbors.get(owner_a, ()):
                raise ValueError(f'Unexpected SPEF coupling: {left} / {right} on {net}')
            pair = tuple(sorted((a, b)))
            if net in mutual[pair]:
                raise ValueError(f'Duplicate SPEF coupling: {pair} on {net}')
            mutual[pair][net] = base._finite(value)
            # The existing reader validates *D_NET and scales all units. Give
            # it one incident value per row and retain the original mutuals.
            line = f'{index} {left if owner_a == net else right} {value}'
        flattened.append(line)
    spef = read_spef('\n'.join(flattened))
    if spef.wires.keys() != neighbors.keys():
        raise ValueError('OpenROAD SPEF net inventory differs from the routed coupons')
    incident = defaultdict(list)
    for pair, ends in mutual.items():
        if len(ends) != 2 or len(set(ends.values())) != 1:
            raise ValueError(f'Asymmetric SPEF coupling: {pair}')
        for name, value in ends.items():
            incident[name].append(value * spef.cap_scale / base.FF_PER_F)
    results = {}
    for name, wire in spef.wires.items():
        if wire.terminals != {f'{name}_a': 'I', f'{name}_z': 'O'}:
            raise ValueError(f'OpenROAD SPEF port inventory differs on {name}')
        resistance = fsum(ohms for _, _, ohms in wire.resistors)
        total = fsum(wire.capacitors.values()) / base.FF_PER_F
        cc = fsum(incident[name])
        if resistance <= 0 or total <= cc:
            raise ValueError(f'Missing positive SPEF resistance or ground capacitance on {name}')
        results[name] = resistance, base.Capacitance(total - cc, cc)
    return results


def _extract(app, data, neighbors, work):
    (work / 'correlation.rules').write_bytes(data)
    spef = base.validate_openrcx_spef_path(work / 'correlation.openrcx.spef')
    spef.unlink(missing_ok=True)
    script = work / 'correlation.tcl'
    script.write_text('''\
read_lef zpdk45.tech.lef
read_def correlation.def
define_process_corner -ext_model_index 0 correlation
extract_parasitics -ext_model_file correlation.rules -version 2.0 -coupling_threshold 0
write_spef correlation.openrcx.spef
puts ZPDK45_DIAGMODEL_EXTRACTED
''', encoding='ascii')
    log = _openroad(app, ['-threads', '1', '-exit', script], work)
    if ('ZPDK45_DIAGMODEL_EXTRACTED' not in log.splitlines() or not spef.is_file()
            or 'Reading extraction model file correlation.rules' not in log):
        raise ValueError('OpenROAD did not complete SPEF extraction using the supplied rules')
    return _read_live_spef(spef.read_text(encoding='ascii'), neighbors)


def _reference(tech, factors, coupon, net_index):
    route = coupon.routes[net_index]
    scale = float(factors.interconnect_c_multiplier) * base.M_PER_NM
    if coupon.section is not None:
        caps = (_field(tech, coupon.section, 24)[net_index],)
    else:
        caps = tuple(base._reference_field(base.Section(
            run.width, run.gap, 1 if run.gap is None else 2, tech.environment(run.level, 0, 0))) for run in route)
    lengths = tuple(run.right - run.left + run.left_pad + run.right_pad for run in route)
    ground = fsum(cap.ground * length * scale for cap, length in zip(caps, lengths, strict=True))
    mutual = fsum(cap.mutual * length * scale for cap, length in zip(caps, lengths, strict=True))
    sheet = fsum((run.right - run.left) * tech.metals[run.level - 1].sheet / run.width for run in route)
    vias = fsum(tech.vias[run.level - 1].ohms for run in route[:-1])
    return (sheet * float(factors.metal_sheet_r_multiplier) + vias * float(factors.via_r_per_cut_multiplier),
            base.Capacitance(ground, mutual))


def _quantities(result):
    r, cap = result
    return dict(r_ohm=r, c_gnd_F=cap.ground, c_c_F=cap.mutual, c_total_F=cap.total)


def _comparison(result, references):
    values = _quantities(result)
    # Percentage error is undefined for spurious coupling against a zero
    # reference. Preserve its signed absolute error in farads in every row.
    return {**values, 'signed_error_pct': {method: {
        quantity: base._bias(value, ref[quantity]) if ref[quantity] or not value else None
        for quantity, value in values.items()} for method, ref in references.items()},
        'c_c_error_F': {method: values['c_c_F'] - ref['c_c_F'] for method, ref in references.items()}}


def _changes(value, baseline):
    return not isclose(value, baseline, abs_tol=SENSITIVITY_F, rel_tol=SENSITIVITY_REL)


def _total_gate(sample, off):
    error = abs(sample['signed_error_pct']['fvm']['c_total_F'])
    return (error <= CORRELATION_LIMIT
            and error + SENSITIVITY_REL * 100 < abs(off['signed_error_pct']['fvm']['c_total_F']))


def _mutual_gate(sample):
    error = sample['signed_error_pct']['fvm']['c_c_F']
    return error is not None and abs(error) <= MUTUAL_LIMIT


def _coupon_metadata(coupon):
    section = coupon.section
    result = dict(context=coupon.context)
    if section:
        result.update(layer_delta=section.upper - section.lower, layers=[section.lower, section.upper],
                      offset_nm=section.offset, pitch_multiple=coupon.pitch_multiple,
                      widths_nm=[section.lower_width, section.upper_width])
    return result


def _measurements(tech, factors, coupons, off, on, probe, native):
    rows = {}
    for coupon in coupons:
        result = dict(_coupon_metadata(coupon), nets={})
        rows[coupon.name] = result
        for index in range(len(coupon.routes)):
            key = f'{coupon.name}_n{index}'
            ref = {}
            if coupon.context != 'crossing':
                ref['fvm'] = _quantities(_reference(tech, factors, coupon, index))
            if coupon.name in native:
                ref['native'] = _quantities(native[coupon.name][f'n{index}'])
            measured = dict(off=_comparison(off[key], ref), on=_comparison(on[key], ref),
                            triple=_comparison(probe[key], ref))
            result['nets'][f'n{index}'] = {**ref, **measured}
        if len(result['nets']) == 2:
            result['diagunder_sensitive'] = _changes(result['nets']['n0']['triple']['c_c_F'],
                                                     result['nets']['n0']['on']['c_c_F'])
    return rows


def _responsive_pairs(rows, corner):
    observed = {name for name, row in rows.items() if row['context'] == 'inter_layer' and row['diagunder_sensitive']}
    expected = EXPECTED_RESPONSIVE[corner]
    if observed != expected:
        raise ValueError(f'{corner} DIAGUNDER responsive pairs changed: missing {sorted(expected - observed)}, '
                         f'unexpected {sorted(observed - expected)}')
    return sorted(observed)


def _baseline_failures(rows):
    failures = []
    for name, row in rows.items():
        for key, net in row['nets'].items():
            off, on = net['off'], net['on']
            if row['context'] in ('isolated', 'same_layer') and on != off:
                failures.append(f'{name}_{key}: baseline changed')
            if row['context'] in ('isolated', 'via'):
                errors = list(on['signed_error_pct'].values())
                if row['context'] == 'via':
                    errors.append({quantity: base._bias(on[quantity], off[quantity])
                                   for quantity in ('r_ohm', 'c_total_F')})
                if any(abs(error['r_ohm']) > base.MAX_RES_ERROR or abs(error['c_total_F']) > CORRELATION_LIMIT
                       for error in errors):
                    failures.append(f'{name}_{key}: baseline R or C_total bias exceeded')
    return failures


def _additive_ground(net):
    on, off, fvm = (net[model] for model in ('on', 'off', 'fvm'))
    error = on['signed_error_pct']['fvm']['c_total_F']
    corrected = _comparison((on['r_ohm'], base.Capacitance(fvm['c_gnd_F'], on['c_c_F'])), {'fvm': fvm})
    return (error > CORRELATION_LIMIT and not _changes(on['c_gnd_F'], off['c_gnd_F'])
            and on['c_gnd_F'] > fvm['c_gnd_F'] and _total_gate(corrected, off))


def _interlayer_gates(rows, responsive):
    mutual_failures, total_failures, additive_ground = [], [], []
    incompatible_references = []
    for name in responsive:
        for key, net in rows[name]['nets'].items():
            label = f'{name}_{key}'
            on, off = net['on'], net['off']
            if not _mutual_gate(on):
                mutual_failures.append(label)
            if not _total_gate(on, off):
                total_failures.append(label)
                if _additive_ground(net):
                    additive_ground.append(label)
            a, b = sorted(net[ref]['c_total_F'] for ref in ('fvm', 'native'))
            if a * (1 + CORRELATION_LIMIT / 100) < b * (1 - CORRELATION_LIMIT / 100):
                incompatible_references.append(label)
    return dict(mutual_cap_gate_status=int(bool(mutual_failures)), mutual_cap_failures=mutual_failures,
                total_cap_gate_status=int(bool(total_failures)), total_cap_failures=total_failures,
                additive_ground_nets=additive_ground, native_fvm_disjoint_total_windows=incompatible_references)


def _coverage(rows):
    scope = defaultdict(lambda: dict(sensitive=[], insensitive=[], on_coupling_F=[], triple_coupling_F=[]))
    for name, row in rows.items():
        if row['context'] != 'inter_layer':
            continue
        label = f"layer_delta_{row['layer_delta']}_offset_{row['pitch_multiple']}p"
        group = scope[label]
        group['sensitive' if row['diagunder_sensitive'] else 'insensitive'].append(name)
        group['on_coupling_F'].append(row['nets']['n0']['on']['c_c_F'])
        group['triple_coupling_F'].append(row['nets']['n0']['triple']['c_c_F'])
    for group in scope.values():
        for field in ('on_coupling_F', 'triple_coupling_F'):
            group[field] = [min(group[field]), max(group[field])]
    return dict(scope)


def _diagnostic_scope(coupons, rows):
    scope = {}
    for coupon in coupons:
        runs = [route[0] for route in coupon.routes]
        result = {**rows[coupon.name], 'layers': [run.level for run in runs], 'widths_nm': [run.width for run in runs]}
        if coupon.context == 'offset_scan':
            section = coupon.section
            edge_overlap = (section.lower_width + section.upper_width) / 2 - section.offset
            result.update(projected_overlap_nm=max(0, edge_overlap), projected_edge_gap_nm=max(0, -edge_overlap))
        if coupon.context == 'crossing':
            result['crossing_angle_degrees'] = 90
        scope[coupon.name] = result
    return scope


def _physical_controls(rows, responsive):
    cases = [row for row in rows.values() if row['context'] == 'inter_layer']
    sensitive = [net for name in responsive for net in rows[name]['nets'].values()]
    shifts = [net['triple']['c_c_F'] - net['on']['c_c_F'] for net in sensitive]
    ratios = [net['triple']['c_c_F'] / net['on']['c_c_F'] for net in sensitive if net['on']['c_c_F'] > 0]
    nominal_passes = sum(_mutual_gate(net['on']) for net in sensitive)
    rejects = [not _mutual_gate(net['triple']) for net in sensitive]
    errors = [net['triple']['signed_error_pct']['fvm']['c_c_F'] for net in sensitive]
    triple_status = 1 if any(rejects) else 0
    linear = len(ratios) == len(sensitive) and all(isclose(ratio, 3, rel_tol=SENSITIVITY_REL) for ratio in ratios)
    off_min = {str(delta): min(net['off']['signed_error_pct']['fvm']['c_total_F']
                              for row in cases if row['layer_delta'] == delta and row['diagunder_sensitive']
                              for net in row['nets'].values())
               for delta in (1, 2)}
    off_mutual_failures = sum(not _mutual_gate(net['off']) for net in sensitive)
    off_status = int(all(bias <= OFF_CONTROL_LIMIT for bias in off_min.values()))
    return dict(corrupted_diagunder_live=dict(status=triple_status, passed=bool(sensitive) and linear
                                              and nominal_passes == sum(rejects) == len(sensitive),
                                              sensitive_nets=len(sensitive), nominal_gate_passed_nets=nominal_passes,
                                              min_shift_F=min(shifts, default=0), max_shift_F=max(shifts, default=0),
                                              mutual_ratio=[min(ratios), max(ratios)] if ratios else [],
                                              triple_fvm_mutual_error_pct=[min(errors), max(errors)],
                                              gate_failed_nets=sum(rejects)),
                diagmodel_off_regression_control=dict(status=off_status, worst_fvm_c_total_error_pct=off_min,
                                                      passed=off_status == 1 and off_mutual_failures == len(sensitive),
                                                      mutual_gate_failed_nets=off_mutual_failures))


def _corner_verdict(rows, responsive):
    return dict(responsive_pairs=responsive, baseline_failures=_baseline_failures(rows),
                live_controls=_physical_controls(rows, responsive), **_interlayer_gates(rows, responsive))


def _verdict(reports, controls=None):
    total_status = max(report['total_cap_gate_status'] for report in reports.values())
    other_failure = any(report['baseline_failures'] or report['mutual_cap_gate_status']
                        or not all(c['passed'] for c in report['live_controls'].values())
                        for report in reports.values())
    if controls is not None:
        other_failure = other_failure or not all(probe['passed'] for probe in controls.values())
    if other_failure:
        outcome = 'failed_diagnostic_checks'
    elif not total_status:
        outcome = 'qualified'
    elif all(report['total_cap_failures'] == report['additive_ground_nets'] for report in reports.values()):
        outcome = 'negative_binary_additive_cgnd'
    else:
        outcome = 'failed_fvm_total_capacitance'
    return dict(status=int(other_failure or total_status), total_cap_gate_status=total_status,
                mutual_cap_gate_status=max(report['mutual_cap_gate_status'] for report in reports.values()),
                qualification_outcome=outcome)


def run_diag_correlation(*, tools_prefix=None):
    """Run OFF, ON and 3× DIAGUNDER against both references at all three corners."""
    return _correlate(_tools_prefix(tools_prefix))[1]


def _correlate(prefix):
    raw = base._inputs()
    tech = base._technology(raw)
    sweeps = _sweeps(tech)
    payload = {}
    reports = {}
    for corner in base.SELECTORS:
        off, data, manifest = _models(raw, tech, corner, sweeps)
        triple = _triple_diagunder(data)
        with TemporaryDirectory(prefix='openrcx-diag-') as name:
            work = Path(name)
            app, version = _pinned_openroad(prefix, work)
            coupons = tuple(_coupons(tech, corner))
            diagnostics = tuple(_diagnostic_coupons(tech)) if corner == 'typ' else ()
            neighbors = _fixtures(tech, coupons + diagnostics, work)
            off_spef = _extract(app, off, neighbors, work)
            on_spef = _extract(app, data, neighbors, work)
            triple_spef = _extract(app, triple, neighbors, work)
            factors = base._corner(raw, corner)
            native = base._native_results(tuple(c.geometry for c in coupons), tech, factors, prefix, work)
            rows = _measurements(tech, factors, coupons, off_spef, on_spef, triple_spef, native)
            responsive = _responsive_pairs(rows, corner)
            diagnostic_rows = _measurements(tech, factors, diagnostics, off_spef, on_spef, triple_spef, {})
        scope = _coverage(rows)
        diagnostic_scope = _diagnostic_scope(diagnostics, diagnostic_rows)
        limits = {name: group['insensitive'] for name, group in scope.items() if group['insensitive']}
        via_ground_bias = {name: {model: base._bias(net[model]['c_gnd_F'], net['off']['c_gnd_F'])
                                  for model in ('on', 'triple')}
                           for name, row in rows.items() if row['context'] == 'via' for net in row['nets'].values()}
        reports[corner] = dict(openroad_diag_scope={**scope, 'diagnostic_coupons': diagnostic_scope},
                               known_binary_limitations=dict(
            no_measurable_response=limits,
            diagnostic_no_measurable_response=[name for name, row in diagnostic_scope.items()
                                               if not row['diagunder_sensitive']],
            via_ground_bias_vs_off_pct=via_ground_bias,
            # Native's local area/edge model can report zero mutual for wires with disjoint projections.
            native_zero_mutual=[name for name, row in rows.items() if row['context'] == 'inter_layer'
                                and row['nets']['n0']['native']['c_c_F'] == 0]),
            parser_warnings=0, measurements=rows, **_corner_verdict(rows, responsive),
            off_rules_sha256=_digest(off), on_rules_sha256=_digest(data), triple_rules_sha256=_digest(triple))
        payload[CORNER_RULES[corner]] = data
        if corner == 'typ':
            payload[MANIFEST] = _json_bytes(manifest)
    return payload, dict(openroad_version=version, extraction_version='2.0', corners=reports, **_verdict(reports))


def _check_manifest(data, manifest, raw):
    digests = {f'{name}_sha256': _digest(value) for name, value in raw.items()}
    digests['openrcx_rules_sha256'] = _digest(data)
    mesh_fields = ('base_mesh_convergence_max_pct', 'diagunder_mesh_convergence_max_pct')
    keys = {*digests, 'corner', 'schema_version', *mesh_fields}
    if (type(manifest) is not dict or manifest.keys() != keys or type(manifest['schema_version']) is not int
            or manifest['schema_version'] != 1 or manifest['corner'] not in tuple(base.SELECTORS)
            or any(type(manifest[key]) not in (int, float) or not 0 <= manifest[key] <= base.MAX_MESH_DELTA
                   for key in mesh_fields)):
        raise ValueError('Invalid DIAGMODEL manifest')
    for key, digest in digests.items():
        if manifest[key] != digest:
            raise ValueError(f'stale_manifest_digest: {key}')
    if data.splitlines()[2:3] != [ON_HEADER.rstrip()] or b' DIAGUNDER\n' not in data:
        raise ValueError('Sealed rules are missing DIAGMODEL ON tables')


def _publish(stage, payload):
    for name, data in payload.items():
        write_private_file(stage / name, data)


def generate_diagmodel_rules(out, corner='typ', *, tools_prefix=None):
    """Publish a new private directory with one live-checked rules file and its manifest."""
    with stage_output(out) as stage:
        raw = base._inputs()
        base._corner(raw, corner)
        tech = base._technology(raw)
        _, data, manifest = _models(raw, tech, corner, _sweeps(tech))
        with TemporaryDirectory(prefix='openrcx-diag-parse-') as name:
            work = Path(name)
            app, _ = _pinned_openroad(_tools_prefix(tools_prefix), work)
            neighbors = _fixtures(tech, tuple(_coupons(tech, corner)), work)
            _extract(app, data, neighbors, work)
        _publish(stage, {RULES: data, MANIFEST: _json_bytes(manifest)})
    return manifest


def _seal_receipt(payload, result):
    body = dict(schema_version=1, files={key: _digest(value) for key, value in payload.items()}, **result)
    return _json_bytes({**body, 'receipt_sha256': _digest(_json_bytes(body))})


def _receipt_fields(record, keys, label):
    if type(record) is not dict or record.keys() != set(keys):
        raise ValueError(f'Invalid DIAGMODEL {label} fields')


def _check_receipt_fields(record, expected, label):
    for key, value in expected.items():
        # Compare JSON types too: Python considers True, 1 and 1.0 equal.
        if key not in record or _json_bytes(record[key]) != _json_bytes(value):
            raise ValueError(f'DIAGMODEL {label} {key} disagrees with evidence')


def _sample_result(sample, label, *, allow_zero_ground=False):
    quantities = ('r_ohm', 'c_gnd_F', 'c_c_F', 'c_total_F')
    if type(sample) is not dict:
        raise ValueError(f'Invalid DIAGMODEL sample {label}')
    values = [sample.get(key) for key in quantities]
    if any(type(value) not in (int, float) or not isfinite(value) for value in values):
        raise ValueError(f'Invalid DIAGMODEL sample {label} quantities')
    resistance, ground, mutual, total = values
    cap = base.Capacitance(ground, mutual)
    if (resistance <= 0 or ground < 0 or mutual < 0 or total <= 0
            or (ground == 0 and (not allow_zero_ground or mutual == 0))
            or not isclose(total, cap.total, rel_tol=1e-12)):
        raise ValueError(f'Invalid DIAGMODEL sample {label} resistance or capacitance')
    return resistance, cap


def _receipt_measurements(rows, coupons, label, *, diagnostic=False):
    _receipt_fields(rows, (coupon.name for coupon in coupons), f'{label} measurements')
    metadata = (_diagnostic_scope(coupons, {coupon.name: _coupon_metadata(coupon) for coupon in coupons})
                if diagnostic else {})
    # Keep capture's coupon order when recomputing the lists of baseline failures.
    ordered = {}
    for coupon in coupons:
        coupon_label = f'{label}/{coupon.name}'
        row = rows[coupon.name]
        if type(row) is not dict or row.get('context') != coupon.context:
            raise ValueError(f'Invalid DIAGMODEL {coupon_label} context')
        if diagnostic:
            _receipt_fields(row, (*metadata[coupon.name], 'nets', 'diagunder_sensitive'), coupon_label)
            _check_receipt_fields(row, metadata[coupon.name], coupon_label)
        elif coupon.section is not None:
            delta = coupon.section.upper - coupon.section.lower
            _check_receipt_fields(row, {'layer_delta': delta}, coupon_label)
        nets = row.get('nets')
        _receipt_fields(nets, (f'n{i}' for i in range(len(coupon.routes))), f'{coupon_label} nets')
        references = ('fvm', 'native') if not diagnostic else (() if coupon.context == 'crossing' else ('fvm',))
        for key, net in nets.items():
            sample_label = f'{coupon_label}/{key}'
            _receipt_fields(net, (*references, 'on', 'off', 'triple'), sample_label)
            refs = {}
            for model in references:
                model_label = f'{sample_label}/{model}'
                result = _sample_result(net[model], model_label, allow_zero_ground=model == 'native')
                _receipt_fields(net[model], _quantities(result), model_label)
                refs[model] = net[model]
            for model in ('on', 'off', 'triple'):
                model_label = f'{sample_label}/{model}'
                result = _sample_result(net[model], model_label)
                expected = _comparison(result, refs)
                _receipt_fields(net[model], expected, model_label)
                # The total was checked within rounding tolerance by _sample_result.
                del expected['c_total_F']
                _check_receipt_fields(net[model], expected, model_label)
        if len(nets) == 2:
            first = nets['n0']
            sensitive = _changes(first['triple']['c_c_F'], first['on']['c_c_F'])
            _check_receipt_fields(row, {'diagunder_sensitive': sensitive}, coupon_label)
        ordered[coupon.name] = row
    return ordered


def _live_control_summaries(reports):
    controls = {}
    for name in LIVE_CONTROLS:
        observed = {corner: row['live_controls'][name] for corner, row in reports.items()}
        passed = all(row['passed'] for row in observed.values())
        controls[name] = dict(status=int(passed), passed=passed, corners=observed)
    return controls


def _file_control_summaries(stale, probes):
    hardening_ok = all(status == 2 for status in probes.values())
    return dict(stale_manifest_digest=dict(status=stale, passed=stale == 2),
                hardening_probes=dict(status=2 if hardening_ok else 0, passed=hardening_ok, probes=probes))


def _receipt_controls(controls, reports):
    label = 'controls'
    expected = _live_control_summaries(reports)
    _receipt_fields(controls, (*expected, 'stale_manifest_digest', 'hardening_probes'), label)
    stale, hardening = controls['stale_manifest_digest'], controls['hardening_probes']
    _receipt_fields(stale, ('status', 'passed'), 'stale_manifest_digest control')
    _receipt_fields(hardening, ('status', 'passed', 'probes'), 'hardening_probes control')
    probes = hardening['probes']
    _receipt_fields(probes, HARDENING_PROBES, 'hardening_probes results')
    if any(type(status) is not int or status not in (0, 2) for status in (stale['status'], *probes.values())):
        raise ValueError('Invalid DIAGMODEL file control status')
    expected.update(_file_control_summaries(stale['status'], probes))
    _check_receipt_fields(controls, expected, label)
    return expected


def _check_receipt_verdict(body, raw, rules_digests):
    corners = body.get('corners')
    _receipt_fields(corners, base.SELECTORS, 'corners')
    tech = base._technology(raw)
    reports = {}
    for corner, report in corners.items():
        if type(report) is not dict:
            raise ValueError(f'Invalid DIAGMODEL {corner} report')
        if report.get('on_rules_sha256') != rules_digests[corner]:
            raise ValueError(f'DIAGMODEL {corner} on_rules_sha256 disagrees with bundled rules')
        try:
            rows = _receipt_measurements(report.get('measurements'), tuple(_coupons(tech, corner)), corner)
            scope = report.get('openroad_diag_scope')
            diagnostics = tuple(_diagnostic_coupons(tech)) if corner == 'typ' else ()
            _receipt_measurements(scope.get('diagnostic_coupons') if type(scope) is dict else None,
                                  diagnostics, f'{corner} diagnostic_coupons', diagnostic=True)
            responsive = _responsive_pairs(rows, corner)
            expected = _corner_verdict(rows, responsive)
        except (OverflowError, TypeError) as error:
            raise ValueError(f'Invalid DIAGMODEL {corner} sample metrics') from error
        _check_receipt_fields(report, dict(parser_warnings=0, **expected), corner)
        reports[corner] = expected
    controls = _receipt_controls(body['controls'], reports) if 'controls' in body else None
    _check_receipt_fields(body, _verdict(reports, controls), 'receipt')


def _verify_bundle(data):
    if data.keys() != RECEIPT_FILES or any(len(content) > FILE_LIMIT for content in data.values()):
        raise ValueError('Unexpected or oversized DIAGMODEL receipt files')
    manifest = strict_json(data[MANIFEST], MANIFEST)
    raw = base._inputs()
    _check_manifest(data[RULES], manifest, raw)
    if manifest['corner'] != 'typ' or _json_bytes(manifest) != data[MANIFEST]:
        raise ValueError('Invalid canonical typ manifest')
    receipt = strict_json(data[RECEIPT], RECEIPT)
    if type(receipt) is not dict or _json_bytes(receipt) != data[RECEIPT]:
        raise ValueError('Invalid canonical receipt')
    body = {key: value for key, value in receipt.items() if key != 'receipt_sha256'}
    digests = {key: _digest(value) for key, value in data.items() if key != RECEIPT}
    if (type(body.get('schema_version')) is not int or body['schema_version'] != 1
            or type(body.get('status')) is not int or body['status'] not in (0, 1)
            or body.get('extraction_version') != '2.0'
            or body.get('files') != digests
            or receipt.get('receipt_sha256') != _digest(_json_bytes(body))):
        raise ValueError('Stale or invalid DIAGMODEL receipt seal')
    _check_receipt_verdict(body, raw, {corner: digests[name] for corner, name in CORNER_RULES.items()})
    return receipt


def verify_receipt(path):
    """Return a sealed receipt after checking private files, digests and verdicts."""
    with receipt_directory(path) as directory:
        if set(os.listdir(directory)) != RECEIPT_FILES:
            raise ValueError('Unexpected DIAGMODEL receipt files')
        data = {name: read_file(directory, name, limit=FILE_LIMIT, private=True) for name in sorted(RECEIPT_FILES)}
    return _verify_bundle(data)


def _refusal(action, reason=None):
    try:
        action()
    except (OSError, ValueError) as error:
        return 2 if reason is None or reason in str(error) else 0
    return 0


def _file_controls(payload, receipt):
    with TemporaryDirectory(prefix='openrcx-diag-controls-') as name:
        work = Path(name)
        out = work / 'valid'
        with stage_output(out) as stage:
            _publish(stage, {**payload, RECEIPT: receipt})
        verify_receipt(out)

        original = payload[RULES]
        (out / RULES).write_bytes(bytes([original[0] ^ 1]) + original[1:])
        stale = _refusal(lambda: verify_receipt(out))
        (out / RULES).write_bytes(original)

        def attempt_publish(destination):
            with stage_output(destination):
                pass

        link = work / 'link'
        link.symlink_to(out, target_is_directory=True)
        probes = dict(symlink=_refusal(lambda: verify_receipt(link)),
                      existing_output=_refusal(lambda: attempt_publish(out)))
        protected = work / 'shared'
        protected.mkdir(mode=0o700)
        protected.chmod(0o777)
        probes['world_writable_parent'] = _refusal(lambda: attempt_publish(protected / 'receipt'))
        (out / RULES).chmod(0o640)
        probes['non_private_file'] = _refusal(lambda: verify_receipt(out))
        (out / RULES).chmod(0o600)
        (work / 'hardlink').hardlink_to(out / RULES)
        probes['hardlink'] = _refusal(lambda: verify_receipt(out))
        (work / 'hardlink').unlink()
        # A lenient parser accepts all three inputs. Canonical encoding or seal failures would
        # also refuse them, so require a parser-specific reason. json.loads auto-detects UTF-16.
        for label, corruption, reason in (
                ('invalid_utf8', '{"value":"x"}'.encode('utf-16'), "'utf-8' codec can't decode"),
                ('duplicate_key', b'{"x":0,"x":1}', 'Duplicate JSON key: x'),
                ('nonfinite', b'{"x":1e999}', 'Nonfinite JSON number: 1e999')):
            (out / RECEIPT).write_bytes(corruption)
            probes[label] = _refusal(lambda: verify_receipt(out), f'{RECEIPT}: {reason}')
    return _file_control_summaries(stale, probes)


def capture(out, *, tools_prefix=None, run_controls=False):
    """Publish the three corners' rules and a verified correlation receipt."""
    with stage_output(out) as stage:
        payload, report = _correlate(_tools_prefix(tools_prefix))
        if run_controls:
            controls = _file_controls(payload, _seal_receipt(payload, report))
            controls.update(_live_control_summaries(report['corners']))
            report['controls'] = controls
            report.update(_verdict(report['corners'], controls))
        bundle = {**payload, RECEIPT: _seal_receipt(payload, report)}
        receipt = _verify_bundle(bundle)
        _publish(stage, bundle)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    generate = commands.add_parser('generate', help='publish one live-checked rules file')
    generate.add_argument('--out', required=True, type=Path)
    generate.add_argument('--corner', choices=base.SELECTORS, default='typ')
    generate.add_argument('--tools-prefix', type=Path)
    collect = commands.add_parser('capture', help='publish rules and a three-corner correlation receipt')
    collect.add_argument('--out', required=True, type=Path)
    collect.add_argument('--tools-prefix', type=Path)
    collect.add_argument('--run-controls', action='store_true')
    verify = commands.add_parser('verify', help='verify a private correlation receipt')
    verify.add_argument('--receipt', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'generate':
            manifest = generate_diagmodel_rules(args.out, args.corner, tools_prefix=args.tools_prefix)
            print(_json_bytes(manifest).decode('utf-8'), end='')
            return 0
        receipt = (capture(args.out, tools_prefix=args.tools_prefix, run_controls=args.run_controls)
                   if args.command == 'capture' else verify_receipt(args.receipt))
        summary = {key: receipt[key] for key in ('status', 'openroad_version', 'receipt_sha256',
                                                'total_cap_gate_status', 'mutual_cap_gate_status',
                                                'qualification_outcome') if key in receipt}
        print(json.dumps(summary, sort_keys=True))
        return receipt['status']
    except (ArithmeticError, ImportError, KeyError, OSError, RuntimeError,
            subprocess.SubprocessError, ValueError) as error:
        print(f'OpenRCX DIAGMODEL: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
