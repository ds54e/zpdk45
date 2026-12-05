# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate and correlate auxiliary OpenRCX 2.0 rules for the full routing stack.

Live OpenROAD 2.0 auxiliary extraction is qualified for isolated minimum-width wires
(no same-layer neighbour and no metal on another layer above or below) and
1×/1× minimum-width via routes (arms 128 wire widths long).
Across driving-pin directions, those via routes read +0.05% to +1.18% in
capacitance. Shorter arms 16 wire widths long read up to +4.1% in resistance
and +10.3% in capacitance in the conservative direction.
The pinned binary's calcRes0 path uses the minimum-width RESOVER resistance
table for wider wires. The gate checks capacitance at all tested wire widths.
OpenRCX 2.0 capacitance on via routes that are not 1× on both metals depends
on which end drives the net and reads up to 22.5% low (straight single-via
routes, including −18.8% on 4×/4× equal-width vias). Native v1.5 RCX remains
canonical for wide wires and for every via route that is not 1× on both metals.

The rules switch the OpenRCX diagonal model off, so OpenROAD ignores signal wires
on other layers that run parallel to a wire. A minimum-width wire over or under
minimum-pitch parallel wires reads 14% to 31% low against native RCX two layers
apart and up to 56% low on adjacent layers. Native v1.5 RCX remains canonical
for every net with signal wires on another layer above or below it.
"""

import sys
sys.dont_write_bytecode = True
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
from itertools import combinations_with_replacement
import json
from math import ceil, fsum, isclose, isfinite
import os
import stat
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from checks.common import job_budget, single_thread_env
from checks.digital.paths.physical import read_spef
from generators.digital.techlef.generate import generate as generate_tech_lef
from generators.pex import corners, rules
from generators.pex.coefficients import Environment, section_mesh

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = 'openrcx-rules.manifest.json'
SELECTORS = {'min': 'low', 'typ': 'typ', 'max': 'high'}
INPUTS = {'stack': 'stack.json', 'rules': 'rules.json', 'corners': corners.FILENAME}
WIDTH_FACTORS = (1, 2, 4)
GAP_FACTORS = (1, 2, 5)
ISOLATED_UM = 100  # OpenRCX end-of-table marker for infinite separation.
MAX_MESH_DELTA = 1.0
SWEEP_STORE_ENV = 'ZPDK45_OPENRCX_SWEEP_STORE'
BASE_SWEEP_SHARDS = 8
MAX_RES_ERROR = 1.0
MAX_FVM_ERROR = 5.0
MAX_NATIVE_ERROR = 10.0
NM_PER_UM = 1000
FF_PER_F = 10**15
M_PER_NM = 1e-9
FF_PER_NM_PER_F_PER_M = FF_PER_F * M_PER_NM


@dataclass(frozen=True)
class Metal:
    name: str
    widths: tuple
    gaps: tuple
    sheet: float
    bottom: float
    top: float


@dataclass(frozen=True)
class Via:
    name: str
    size: float
    ohms: float
    enclosure: tuple

    def lef_geometry(self, level, bottom, top):
        # Match the shipped technology LEF's aliases and bounding box.
        directions = []
        aliases = (self.name.upper() + '_H',)
        for metal, enclosure, horizontal in zip((bottom, top), self.enclosure,
                                                 (level % 2, (level + 1) % 2), strict=True):
            along = max(self.size + 2 * enclosure, metal.widths[0])
            across = max(self.size, metal.widths[0])
            directions.append((along, across) if horizontal else (across, along))
            if along != across:
                aliases = (self.name.upper() + '_H', self.name.upper() + '_V')
        return aliases, tuple(map(max, zip(*directions, strict=True)))


@dataclass(frozen=True)
class Technology:
    metals: tuple
    vias: tuple
    bands: tuple
    grid: float

    @property
    def dbu_per_nm(self):
        return Fraction(str(self.grid)).denominator

    def environment(self, level, lower, upper):
        wire = self.metals[level - 1]
        low = self.bands[0][0] if lower == 0 else self.metals[lower - 1].top
        high = self.metals[upper - 1].bottom if upper else wire.top
        bands = []
        for start, stop, eps in self.bands:
            start, stop = max(start, low) - low, min(stop, high) - low
            if start < stop:
                if bands and bands[-1][2] == eps:
                    start = bands.pop()[0]
                bands.append((start, stop, eps))
        return Environment(wire.top - wire.bottom, wire.bottom - low, high - wire.top if upper else None,
                           tuple(bands))


def _technology(raw):
    stack = json.loads(raw['stack'])
    rules.validate_stack(stack)
    design = json.loads(raw['rules'])['rules']
    by_id = {row['id']: row for row in design}
    if len(by_id) != len(design):
        raise ValueError('Duplicate rule ID')
    grid = rules.positive(by_id['GRID.1']['value'], 'GRID.1') / NM_PER_UM  # pm to nm
    oxide = stack['field_oxide_reference']
    depth = rules.positive(oxide['depth_nm']['value'], 'field oxide depth')
    epsilon = rules.positive(oxide['eps_r']['value'], 'field oxide permittivity')
    bands = [(-depth, 0, epsilon)]
    routing = tuple(row['layer'] for row in stack['rows'] if row.get('layer', '').startswith('metal'))
    if not routing or routing != tuple(f'metal{i}' for i in range(1, len(routing) + 1)):
        raise ValueError('Invalid routing layer order')
    metals, vias = [], []
    for row in stack['rows']:
        bottom, top, eps = (row[key]['value'] for key in ('bottom_nm', 'top_nm', 'eps_r'))
        bands.append((bottom, top, eps))
        layer = row.get('layer')
        if layer in routing:
            minimum = rules.positive(by_id[layer.upper() + '.1']['value'], layer + ' width')
            spacing = rules.positive(max(rule['value'] for rule in design
                                         if rule['kind'] == 'space' and layer in rule['layers']), layer + ' spacing')
            sheet = rules.number(row['sheet_res_ohm_sq'], layer)
            metals.append(Metal(layer, tuple(f * minimum for f in WIDTH_FACTORS),
                                tuple(f * spacing for f in GAP_FACTORS), sheet, bottom, top))
        if layer is None and metals:
            name = row['via_layer']
            size = rules.number(row['via_size_nm'], name)
            if size != by_id[name.upper() + '.1']['value']:
                raise ValueError(f'{name}: stack cut size differs from the design rule')
            lands = routing[len(metals) - 1:len(metals) + 1]
            enclosure = tuple(max(rule['value'] for rule in design if rule['kind'].startswith('enclosure')
                                  and land in rule['layers'] and name in (rule.get('relative_to') or ()))
                              for land in lands)
            vias.append(Via(name, size, rules.number(row['via_res_ohm'], name), enclosure))
    if tuple(v.name for v in vias) != tuple(f'via{i}' for i in range(1, len(routing))):
        raise ValueError('Missing routing layers or via transitions')
    return Technology(tuple(metals), tuple(vias), tuple(bands), grid)


def _inputs():
    return {name: (ROOT / 'tech' / filename).read_bytes() for name, filename in INPUTS.items()}


def _corner(raw, corner):
    if corner not in SELECTORS:
        raise ValueError('Select min, typ or max')
    return corners.parse_corners(raw['corners'], corners.FILENAME)[SELECTORS[corner]]


@dataclass(frozen=True)
class Capacitance:
    ground: float
    mutual: float

    @property
    def total(self):
        return self.ground + self.mutual


@dataclass(frozen=True)
class Section:
    width: float
    gap: float | None
    wires: int
    environment: Environment


def _field(case, resolution):
    from generators.pex.field_solver import solve

    solution = solve(*section_mesh(case.environment, (case.width,) * case.wires, case.gap, resolution=resolution))
    names = solution.terminals
    index = names.index(f'wire{case.wires // 2}')
    row = solution.matrix_F_per_m[index]
    ground = -fsum(row[i] for i, name in enumerate(names) if name in ('lower', 'upper'))
    mutual = -fsum(row[i] for i, name in enumerate(names) if name.startswith('wire') and i != index)
    cap = Capacitance(ground, mutual)
    if ground <= 0 or mutual < 0 or (case.wires > 1 and mutual == 0) or not isclose(
            cap.total, row[index], rel_tol=1e-8):
        raise ValueError(f'Invalid field solution for {case}')
    return cap


def _bias(actual, expected):
    if expected == 0:
        return 0.0 if actual == 0 else float('inf')
    return (actual - expected) / expected * 100


def _cap_delta(actual, expected):
    return max(abs(_bias(a, b)) for a, b in zip((actual.ground, actual.mutual, actual.total),
                                               (expected.ground, expected.mutual, expected.total), strict=True))


def _qualify(case):
    coarse = _field(case, 12)
    for resolution in (18, 26, 36):
        refined = _field(case, resolution)
        delta = _cap_delta(coarse, refined)
        if delta <= MAX_MESH_DELTA:
            return refined, delta
        coarse = refined
    raise ValueError(f'mesh_convergence_exceeded: {case}, delta {delta:.9g}%')


def _context_headers(level, family, metal_count):
    if family in ('RESOVER', 'OVER', 'OVER0', 'OVER1'):
        for lower in range(level):
            yield (lower, 0), f'Metal {level} {family} {lower}'
    elif family in ('UNDER', 'UNDER0', 'UNDER1'):
        for upper in range(level + 1, metal_count + 1):
            yield (0, upper), f'Metal {level} {family} {upper}'
    else:
        for lower in range(1, level):
            for upper in range(level + 1, metal_count + 1):
                yield (lower, upper), f'Metal {level} OVER {lower} UNDER {upper}'


def _families(level, metal_count):
    yield from ('RESOVER', 'OVER', 'OVER0', 'OVER1')
    if level < metal_count:
        yield from ('UNDER', 'UNDER0', 'UNDER1')
        if level > 1:
            yield from ('OVERUNDER', 'OVERUNDER0', 'OVERUNDER1')


def _sections(tech):
    for level, metal in enumerate(tech.metals, 1):
        for family in ('OVER', 'UNDER', 'OVERUNDER'):
            for (lower, upper), _ in _context_headers(level, family, len(tech.metals)):
                env = tech.environment(level, lower, upper)
                for width in metal.widths:
                    yield Section(width, None, 1, env)
                    for gap in metal.gaps:
                        yield Section(width, gap, 2, env)
                        yield Section(width, gap, 3, env)


def _open_private_sweep_directory(path, *, dir_fd=None):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = None
    try:
        if dir_fd is None:
            if not path.is_absolute() or '..' in path.parts:
                raise ValueError(f'Invalid OpenRCX sweep store directory: {path}')
            fd = os.open('/', flags)
            for part in path.parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
        else:
            fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError as exc:
        if fd is not None:
            os.close(fd)
        raise ValueError(f'Invalid OpenRCX sweep store directory: {path}') from exc
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISDIR(mode) or mode & 0o077:
            raise ValueError(f'OpenRCX sweep store directory must be private: {path}')
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_sweep_store():
    """Return an open directory descriptor, or None when the store is unset."""
    path = os.environ.get(SWEEP_STORE_ENV)
    if path is None:
        return None
    if not path:
        raise ValueError(f'{SWEEP_STORE_ENV} must name a private directory')
    return _open_private_sweep_directory(Path(path))


@contextmanager
def _sweep_store():
    store = _open_sweep_store()
    try:
        yield store
    finally:
        if store is not None:
            os.close(store)


def _sweep_cache_key(tech, items, *, extra_paths=()):
    paths = (
        *(ROOT / 'tech' / filename for filename in INPUTS.values()),
        ROOT / 'generators/pex/field_solver.py',
        ROOT / 'generators/pex/coefficients.py',
        ROOT / 'generators/pex/rules.py',
        ROOT / 'tools/v22_openrcx_rules.py',
        *extra_paths,
    )
    digest = sha256()
    inputs = json.dumps([asdict(tech), [asdict(item) for item in items]],
                        sort_keys=True, allow_nan=False, separators=(',', ':')).encode('utf-8')
    digest.update(len(inputs).to_bytes(8, 'big'))
    digest.update(inputs)
    for path in paths:
        data = path.read_bytes()
        digest.update(len(data).to_bytes(8, 'big'))
        digest.update(data)
    return digest.hexdigest()


def _read_sweep_shard(directory, name, items, *, diagonal):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f'Invalid OpenRCX sweep shard: {name}') from exc
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ValueError(f'Invalid OpenRCX sweep shard: {name}')
        try:
            with open(fd, 'r', encoding='utf-8', closefd=False) as stream:
                rows = json.load(stream)
        except (ValueError, RecursionError) as exc:
            raise ValueError(f'Invalid OpenRCX sweep shard: {name}') from exc
    finally:
        os.close(fd)
    if type(rows) is not list or len(rows) != len(items):
        raise ValueError(f'Invalid OpenRCX sweep shard length: {name}')
    solved = []
    for item, row in zip(items, rows, strict=True):
        if (type(row) is not list or len(row) != 3
                or any(type(value) is not float or not isfinite(value) for value in row)
                or not 0 <= row[2] <= MAX_MESH_DELTA):
            raise ValueError(f'Invalid OpenRCX sweep shard row: {name}')
        ground, mutual, delta = row
        cap = Capacitance(ground, mutual)
        requires_mutual = diagonal or item.gap is not None
        if (ground <= 0 or not isfinite(cap.total) or not cap.total >= mutual >= 0
                or (mutual > 0) != requires_mutual):
            raise ValueError(f'Invalid OpenRCX sweep shard row: {name}')
        solved.append((cap, delta))
    return solved


def _write_sweep_shard(directory, name, solved):
    temporary = f'.{name}-{uuid4().hex}.tmp'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(temporary, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            rows = [[cap.ground, cap.mutual, delta] for cap, delta in solved]
            json.dump(rows, stream, allow_nan=False, separators=(',', ':'))
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _sweep_shard(directory, stem, items, solver, *, diagonal, wait):
    name = stem + '.json'
    solved = _read_sweep_shard(directory, name, items, diagonal=diagonal)
    if solved is not None:
        return solved
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        lock = os.open(stem + '.lock', flags, 0o600, dir_fd=directory)
    except OSError as exc:
        raise ValueError(f'Invalid OpenRCX sweep lock: {stem}') from exc
    try:
        mode = os.fstat(lock).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise ValueError(f'Invalid OpenRCX sweep lock: {stem}')
        if wait:
            fcntl.flock(lock, fcntl.LOCK_SH)
            solved = _read_sweep_shard(directory, name, items, diagonal=diagonal)
            if solved is not None:
                return solved
            # The peer released its lock without committing. Release our shared
            # lock before queuing for exclusive access and checking again.
            fcntl.flock(lock, fcntl.LOCK_UN)
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None
        solved = _read_sweep_shard(directory, name, items, diagonal=diagonal)
        if solved is not None:
            return solved
        solved = list(map(solver, items))
        _write_sweep_shard(directory, name, solved)
        return solved
    finally:
        os.close(lock)


def _sweep_values(items, solved):
    return ({item: cap for item, (cap, _) in zip(items, solved, strict=True)},
            max((delta for _, delta in solved), default=0.0))


def _cooperative_sweep(store, namespace, tech, items, solver, shard_count, *, shard_index=None, extra_paths=()):
    """Solve available shards first, then wait for any shards held by peers."""
    cache_key = _sweep_cache_key(tech, items, extra_paths=extra_paths)
    diagonal = namespace == 'diag'
    try:
        os.mkdir(cache_key, 0o700, dir_fd=store)
    except FileExistsError:
        pass
    directory = _open_private_sweep_directory(cache_key, dir_fd=store)
    try:
        indices = range(shard_count) if shard_index is None else (shard_index,)
        pending = []
        results = {}
        for index in indices:
            stem = f'{namespace}-{index:02d}-of-{shard_count:02d}'
            shard = items[index::shard_count]
            solved = _sweep_shard(directory, stem, shard, solver, diagonal=diagonal, wait=False)
            if solved is None:
                pending.append((stem, shard))
            else:
                results.update(zip(shard, solved, strict=True))
        for stem, shard in pending:
            solved = _sweep_shard(directory, stem, shard, solver, diagonal=diagonal, wait=True)
            results.update(zip(shard, solved, strict=True))
        selected = items if shard_index is None else items[shard_index::shard_count]
        return _sweep_values(selected, [results[item] for item in selected])
    finally:
        os.close(directory)


def solve_base_sweep_shard(tech, shard_index, shard_count=BASE_SWEEP_SHARDS):
    if not 0 <= shard_index < shard_count:
        raise ValueError('Invalid base sweep shard index')
    return _qualified_sweep(tech, shard_index=shard_index, shard_count=shard_count)


def _qualified_sweep(tech, *, shard_index=None, shard_count=BASE_SWEEP_SHARDS):
    with _sweep_store() as store:
        if store is not None:
            cases = tuple(dict.fromkeys(_sections(tech)))
            return _cooperative_sweep(store, 'base', tech, cases, _qualify,
                                      shard_count, shard_index=shard_index)
    if shard_index is not None:
        cases = tuple(dict.fromkeys(_sections(tech)))[shard_index::shard_count]
        return _sweep_values(cases, list(map(_qualify, cases)))
    return _qualified_sweep_local(tech)


@lru_cache(maxsize=1)
def _qualified_sweep_local(tech):
    cases = tuple(dict.fromkeys(_sections(tech)))
    slots = min(5, job_budget() - 1)
    if slots < 2:
        results = list(map(_qualify, cases))
    else:
        with ProcessPoolExecutor(max_workers=slots) as pool:
            results = list(pool.map(_qualify, cases, chunksize=4))
    return ({case: cap for case, (cap, _) in zip(cases, results, strict=True)},
            max(delta for _, delta in results))


def _numeric_row(*values):
    return ' '.join(format(value, '.17g') for value in values)


def _format_rules(tech, selector, corner, sweep):
    # OpenRCX reads geometry in um, distributed R in ohm/nm, and C in fF/nm.
    # The v2 evaluator takes half of the total ground per side. In open tables
    # it also doubles the coupling row for the one remaining neighbour.
    metal_count = len(tech.metals)
    text = ['Extraction Rules for OpenRCX', 'Version 1.2', 'DIAGMODEL OFF', f'LayerCount {metal_count}',
            'DensityRate 1 0', f'Corners 1 : {selector}', 'DensityModel 0']
    for level, metal in enumerate(tech.metals, 1):
        for family in _families(level, metal_count):
            text.append(f'Metal {level} {family}')
            text.append(f'WIDTH Table {len(metal.widths)} entries: ' + _numeric_row(
                *(w / NM_PER_UM for w in metal.widths)))
            for (lower, upper), header in _context_headers(level, family, metal_count):
                text.append(header)
                env = tech.environment(level, lower, upper)
                for width in metal.widths:
                    wire_r = metal.sheet * float(corner.metal_sheet_r_multiplier) / width
                    if family == 'RESOVER':
                        axes = (0, *(g / NM_PER_UM for g in metal.gaps), ISOLATED_UM)
                        rows = [(a, b, 0, wire_r) for a, b in combinations_with_replacement(axes, 2)]
                    else:
                        scale = float(corner.interconnect_c_multiplier) * FF_PER_NM_PER_F_PER_M / 2
                        wires = 2 if family.endswith(('0', '1')) else 3
                        rows = []
                        for gap in (*metal.gaps, None):
                            cap = sweep[Section(width, gap, wires if gap is not None else 1, env)]
                            rows.append((ISOLATED_UM if gap is None else gap / NM_PER_UM,
                                         cap.mutual * scale, cap.ground * scale, wire_r))
                    text.append(f'DIST count {len(rows)} width {_numeric_row(width / NM_PER_UM)}')
                    text.extend(_numeric_row(*row) for row in rows)
                    text.append('END DIST')
    via_rows = []
    for level, via in enumerate(tech.vias, 1):
        ohms = via.ohms * float(corner.via_r_per_cut_multiplier)
        names, bounds = via.lef_geometry(level, *tech.metals[level - 1:level + 1])
        dx, dy = (round(value * tech.dbu_per_nm) for value in bounds)
        for name in names:
            via_rows.append(f'{_numeric_row(ohms)} {name} cuts 1 TopMetal {level + 1} BotMetal {level} '
                            f'dx {dx} dy {dy}')
    text.append(f'VIARES {len(via_rows)} Default LEF Vias:')
    text.extend(via_rows)
    text.append('END VIARES')
    text.append('END DensityModel 0')
    return ('\n'.join(text) + '\n').encode('ascii')


def _atomic_write(path, data):
    with NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}.', delete=False) as stream:
        pending = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def generate_openrcx_rules(output, corner='typ'):
    """Write a rules file and its adjacent seal. Use a separate directory per corner."""
    output = Path(output)
    if output.suffix != '.rules':
        raise ValueError('OpenRCX rules output must end in .rules')
    raw = _inputs()
    factors = _corner(raw, corner)
    tech = _technology(raw)
    sweep, delta = _qualified_sweep(tech)
    data = _format_rules(tech, corner, factors, sweep)
    seal = {'schema_version': 1, 'corner': corner, 'mesh_convergence_max_pct': delta,
            'openrcx_rules_sha256': sha256(data).hexdigest(),
            **{f'{name}_sha256': sha256(contents).hexdigest() for name, contents in raw.items()}}
    output.parent.mkdir(parents=True, exist_ok=True)
    # Serialize writers sharing the sidecar. A crash between replacements leaves
    # an unverifiable pair, which readers refuse by checking the exact bytes.
    from fcntl import flock, LOCK_EX
    directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(directory, LOCK_EX)
        _atomic_write(output, data)
        _atomic_write(output.with_name(MANIFEST), (json.dumps(seal, indent=2, sort_keys=True) + '\n').encode('ascii'))
        os.fsync(directory)
    finally:
        os.close(directory)
    return seal


def _unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('Duplicate manifest field')
    return result


def _verified_manifest(path, data, raw):
    seal = json.loads(path.with_name(MANIFEST).read_bytes(), object_pairs_hook=_unique_object)
    digests = {f'{name}_sha256': sha256(value).hexdigest() for name, value in raw.items()}
    digests['openrcx_rules_sha256'] = sha256(data).hexdigest()
    if (not isinstance(seal, dict) or set(seal) != {*digests, 'corner', 'schema_version', 'mesh_convergence_max_pct'}
            or type(seal['schema_version']) is not int or seal['schema_version'] != 1
            or not isinstance(seal['corner'], str) or seal['corner'] not in SELECTORS):
        raise ValueError('Invalid OpenRCX rules manifest')
    if type(seal['mesh_convergence_max_pct']) not in (int, float) or not (
            0 <= seal['mesh_convergence_max_pct'] <= MAX_MESH_DELTA):
        raise ValueError('Invalid OpenRCX mesh convergence in manifest')
    for key, digest in digests.items():
        if seal[key] != digest:
            raise ValueError(f'stale_manifest_digest: {key}')
    return seal


def verify_rules_manifest(rules_path):
    """Verify the seal against the rules bytes and the three shipped declarations."""
    path = Path(rules_path)
    return _verified_manifest(path, path.read_bytes(), _inputs())


def validate_openrcx_spef_path(path):
    """Admit only the alternate suffix and refuse aliases of existing files."""
    path = Path(path)
    suffix = '.openrcx.spef'
    if len(path.name) <= len(suffix) or not path.name.endswith(suffix):
        raise ValueError('OpenRCX output must end in .openrcx.spef')
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('OpenRCX output must be a regular, unaliased file')
    return path


@dataclass(frozen=True)
class ParsedRules:
    corner: str
    widths_um: dict
    resistance: dict  # (level, lower, width_um, left_um, right_um) -> ohm/nm
    capacitance: dict  # (level, family, lower, upper, width_um, gap_um) -> (fF/nm, fF/nm, ohm/nm)
    vias: dict  # Cut-layer name -> ohm/cut
    via_aliases: dict  # LEF via name -> bounding-box width and height in DBU


class _RulesReader:
    def __init__(self, data):
        self.lines = iter(line.split() for line in data.decode('ascii').splitlines() if line.strip())

    def take(self, prefix=(), count=None):
        line = next(self.lines, [])
        if line[:len(prefix)] != list(prefix) or (count is not None and len(line) != count) or not line:
            raise ValueError(f'Invalid OpenRCX rules: expected {" ".join(prefix) or "numeric row"}, got {line!r}')
        return line

    def expect(self, line):
        fields = line.split()
        self.take(fields, len(fields))

    def distance_rows(self, width):
        header = self.take(('DIST', 'count'), 5)
        if header[3] != 'width' or _finite(header[4]) != width:
            raise ValueError('Invalid OpenRCX DIST width')
        count = int(header[2])
        if count < 1:
            raise ValueError('Empty OpenRCX DIST table')
        rows = [tuple(map(_finite, self.take(count=4))) for _ in range(count)]
        self.expect('END DIST')
        return rows


def _finite(token):
    value = float(token)
    if not isfinite(value) or value < 0:
        raise ValueError('Invalid OpenRCX numeric value')
    return value


def _parse_rules(data, metal_count):
    reader = _RulesReader(data)
    reader.expect('Extraction Rules for OpenRCX')
    reader.expect('Version 1.2')
    reader.expect('DIAGMODEL OFF')
    reader.expect(f'LayerCount {metal_count}')
    reader.expect('DensityRate 1 0')
    selector = reader.take(('Corners', '1', ':'), 4)[3]
    if selector not in SELECTORS:
        raise ValueError('Invalid OpenRCX corner')
    reader.expect('DensityModel 0')
    axes, resistances, caps, vias = {}, {}, {}, {}
    for level in range(1, metal_count + 1):
        for family in _families(level, metal_count):
            reader.expect(f'Metal {level} {family}')
            header = reader.take(('WIDTH', 'Table'))
            widths = tuple(map(_finite, header[4:]))
            if (header[2:4] != [str(len(WIDTH_FACTORS)), 'entries:'] or len(widths) != len(WIDTH_FACTORS)
                    or not 0 < widths[0] < widths[1] < widths[2]):
                raise ValueError('Invalid OpenRCX width table')
            if widths != axes.setdefault(level, widths):
                raise ValueError('Inconsistent OpenRCX width axes')
            for (lower, upper), context in _context_headers(level, family, metal_count):
                reader.expect(context)
                for width in widths:
                    rows = reader.distance_rows(width)
                    if family == 'RESOVER':
                        gaps = tuple(sorted({b for a, b, _, _ in rows if a == 0}))
                        if (len(gaps) != len(GAP_FACTORS) + 2 or gaps[0] != 0 or gaps[-1] != ISOLATED_UM
                                or [(a, b) for a, b, _, _ in rows] != list(combinations_with_replacement(gaps, 2))):
                            raise ValueError('Invalid OpenRCX RESOVER axes')
                        for a, b, unused, resistance in rows:
                            if unused != 0 or resistance <= 0:
                                raise ValueError('Invalid OpenRCX RESOVER value')
                            resistances[level, lower, width, a, b] = resistance
                    else:
                        if (len(rows) != len(GAP_FACTORS) + 1 or rows[-1][:2] != (ISOLATED_UM, 0)
                                or not 0 < rows[0][0] < rows[1][0] < rows[2][0] < rows[3][0]):
                            raise ValueError('Invalid OpenRCX capacitance axes')
                        for gap, coupling, fringe, resistance in rows:
                            if fringe <= 0 or resistance <= 0 or (gap != ISOLATED_UM and coupling <= 0):
                                raise ValueError('Invalid OpenRCX capacitance row')
                            caps[level, family, lower, upper, width, gap] = coupling, fringe, resistance
    header = reader.take(('VIARES',), 5)
    if header[2:] != ['Default', 'LEF', 'Vias:'] or not metal_count - 1 <= int(header[1]) <= 2 * (metal_count - 1):
        raise ValueError('Invalid OpenRCX VIARES header')
    aliases = {}
    for _ in range(int(header[1])):
        value, name, cuts, count, top, upper, bot, lower, dx, x_dbu, dy, y_dbu = reader.take(count=12)
        level = int(lower)
        if (cuts, count, top, upper, bot, lower, dx, dy) != (
                'cuts', '1', 'TopMetal', str(level + 1), 'BotMetal', str(level), 'dx', 'dy') or not (
                1 <= level < metal_count and name in (f'VIA{level}_H', f'VIA{level}_V') and name not in aliases):
            raise ValueError('Invalid OpenRCX via row')
        resistance = _finite(value)
        bbox = int(x_dbu), int(y_dbu)
        if resistance <= 0 or min(bbox) <= 0 or resistance != vias.setdefault(f'via{level}', resistance):
            raise ValueError('res_correlation_exceeded: invalid or inconsistent OpenRCX via values')
        aliases[name] = bbox
    if any(f'VIA{level}_H' not in aliases for level in range(1, metal_count)):
        raise ValueError('Invalid OpenRCX VIARES coverage')
    reader.expect('END VIARES')
    reader.expect('END DensityModel 0')
    if next(reader.lines, None) is not None:
        raise ValueError('Unexpected trailing OpenRCX rules data')
    return ParsedRules(selector, axes, resistances, caps, vias, aliases)


def parse_openrcx_rules(path):
    """Read the generated OpenRCX subset independently of the sweep and manifest."""
    return _parse_rules(Path(path).read_bytes(), len(_technology(_inputs()).metals))


def _check_resistance(model, tech, factors):
    axes = {level: (0, *(gap / NM_PER_UM for gap in metal.gaps), ISOLATED_UM)
            for level, metal in enumerate(tech.metals, 1)}
    expected_widths = {level: tuple(w / NM_PER_UM for w in metal.widths)
                       for level, metal in enumerate(tech.metals, 1)}
    if model.widths_um != expected_widths:
        raise ValueError('OpenRCX widths differ from the shipped rules')
    aliases = {}
    for level, via in enumerate(tech.vias, 1):
        names, bounds = via.lef_geometry(level, *tech.metals[level - 1:level + 1])
        bbox = tuple(round(value * tech.dbu_per_nm) for value in bounds)
        aliases.update(dict.fromkeys(names, bbox))
    if model.via_aliases != aliases:
        raise ValueError('OpenRCX vias differ from the generated technology LEF')
    values = [(via.name, model.vias[via.name], via.ohms * float(factors.via_r_per_cut_multiplier))
              for via in tech.vias]
    sheet = float(factors.metal_sheet_r_multiplier)
    for (level, family, lower, upper, width, gap), (_, _, resistance) in model.capacitance.items():
        if gap not in axes[level][1:]:
            raise ValueError(f'metal{level}: OpenRCX DIST spacing differs from the shipped rules')
        values.append((f'metal{level} {family}', resistance * (width * NM_PER_UM),
                       tech.metals[level - 1].sheet * sheet))
    for (level, lower, width, left, right), resistance in model.resistance.items():
        if left not in axes[level] or right not in axes[level]:
            raise ValueError(f'metal{level}: OpenRCX RESOVER spacing differs from the shipped rules')
        values.append((f'metal{level} RESOVER', resistance * width * NM_PER_UM,
                       tech.metals[level - 1].sheet * sheet))
    for name, actual, expected in values:
        if not isclose(actual, expected, rel_tol=1e-12):
            raise ValueError(f'res_correlation_exceeded: {name} has {actual:.9g} ohm, expected {expected:.9g}')


def _check_plane_tables(model, tech, factors, mesh_claim):
    sweep, delta = _qualified_sweep(tech)
    if not isclose(delta, mesh_claim, rel_tol=1e-8, abs_tol=1e-8):
        raise ValueError('OpenRCX manifest mesh convergence differs from the qualified sweep')
    scale = 2 / (float(factors.interconnect_c_multiplier) * FF_PER_NM_PER_F_PER_M)
    for (level, family, lower, upper, width, gap), (coupling, fringe, _) in model.capacitance.items():
        metal = tech.metals[level - 1]
        width_nm = next(w for w in metal.widths if w / NM_PER_UM == width)
        gap_nm = None if gap == ISOLATED_UM else next(g for g in metal.gaps if g / NM_PER_UM == gap)
        wires = 1 if gap_nm is None else 2 if family.endswith(('0', '1')) else 3
        section = Section(width_nm, gap_nm, wires, tech.environment(level, lower, upper))
        error = _cap_delta(Capacitance(fringe * scale, coupling * scale), sweep[section])
        if error > MAX_FVM_ERROR:
            raise ValueError(f'cap_correlation_exceeded: metal{level} {family} {lower}/{upper} '
                             f'width {width:g} spacing {gap:g} vs 2D FVM, {error:.9g}%')


@dataclass(frozen=True)
class Run:
    level: int
    width: float
    left: float
    right: float
    left_pad: float
    right_pad: float
    y: float = 0
    gap: float | None = None

    @property
    def rect(self):
        return self.left - self.left_pad, self.y - self.width / 2, self.right + self.right_pad, self.y + self.width / 2


@dataclass(frozen=True)
class Coupon:
    name: str
    routes: tuple  # Each route has serial runs and one cut between adjacent levels.


def _coupons(tech):
    for level, metal in enumerate(tech.metals, 1):
        for f, width in zip(WIDTH_FACTORS, metal.widths, strict=True):
            for g, gap in zip((*GAP_FACTORS, 'isolated'), (*metal.gaps, None), strict=True):
                # Separate layouts keep the isolated controls outside the coupling cutoff.
                wire = Run(level, width, 0, 128 * width, tech.grid, tech.grid, gap=gap)
                other = Run(level, width, 0, 128 * width, tech.grid, tech.grid,
                            y=width + gap, gap=gap) if gap is not None else None
                yield Coupon(f'metal{level}_{f}w_{g}', ((wire,), (other,)) if other else ((wire,),))
        width = metal.widths[0]
        yield Coupon(f'metal{level}_short', ((Run(level, width, 0, 16 * width, tech.grid, tech.grid),),))
    yield from _via_coupons(tech, minimum_width=False)


def _via_coupons(tech, *, minimum_width):
    for level, via in enumerate(tech.vias, 1):
        lower, upper = tech.metals[level - 1:level + 1]
        low, high = (lower.widths[0], upper.widths[0]) if minimum_width else (lower.widths[2], upper.widths[1])
        left = Run(level, low, -128 * low, 0, tech.grid, via.size / 2 + via.enclosure[0])
        right = Run(level + 1, high, 0, 128 * high, via.size / 2 + via.enclosure[1], tech.grid)
        name = f'{via.name}_1w' if minimum_width else via.name
        yield Coupon(name, ((left, right),))


@lru_cache(maxsize=256)
def _reference_field(case):
    # Use a separate mesh from the qualified generation sweep.
    return _field(case, 24)


def _reference_and_model(model, tech, factors, corpus):
    cap_factor = float(factors.interconnect_c_multiplier)
    output = {}
    for coupon in corpus:
        comparison = {}
        for index, route in enumerate(coupon.routes):
            resistance, grounds, mutuals, fvm_grounds, fvm_mutuals = 0., [], [], [], []
            for run in route:
                width = run.width / NM_PER_UM
                gap = ISOLATED_UM if run.gap is None else run.gap / NM_PER_UM
                length = run.right - run.left
                metal = run.level
                left_gap, right_gap = (0, 0) if run.gap is None else (0, gap)
                resistance += length * model.resistance[metal, 0, width, left_gap, right_gap]
                cap_length = (length + run.left_pad + run.right_pad) * M_PER_NM
                case = Section(run.width, run.gap, 1 if run.gap is None else 2, tech.environment(metal, 0, 0))
                fvm = _reference_field(case)
                family = 'OVER' if run.gap is None else 'OVER0'
                coupling, fringe, _ = model.capacitance[metal, family, 0, 0, width, gap]
                factor = cap_length * 2 / FF_PER_NM_PER_F_PER_M
                grounds.append(fringe * factor)
                mutuals.append(coupling * factor)
                fvm_grounds.append(fvm.ground * cap_length * cap_factor)
                fvm_mutuals.append(fvm.mutual * cap_length * cap_factor)
            for run in route[:-1]:
                resistance += model.vias[f'via{run.level}']
            cap = Capacitance(fsum(grounds), fsum(mutuals))
            fvm = Capacitance(fsum(fvm_grounds), fsum(fvm_mutuals))
            if _cap_delta(cap, fvm) > MAX_FVM_ERROR:
                raise ValueError(f'cap_correlation_exceeded: {coupon.name}/{index} vs 2D FVM, '
                                 f'{_cap_delta(cap, fvm):.9g}%')
            comparison[f'n{index}'] = resistance, cap, fvm
        output[coupon.name] = comparison
    return output


def _tool(prefix, name):
    return prefix / 'bin' / name


def _run_tool(command, work, extra=None):
    env = single_thread_env(extra={'PYTHONDONTWRITEBYTECODE': '1', 'QT_QPA_PLATFORM': 'offscreen', **(extra or {})})
    process = subprocess.run(command, cwd=work, env=env, text=True, capture_output=True, timeout=120)
    if process.returncode:
        raise ValueError(f'{Path(command[0]).name} exited {process.returncode}: '
                         f'{(process.stdout + process.stderr).strip()}')
    return process.stdout


# KLayout's application exposes RNetExtractor. The PyPI wheel supplies geometry
# classes in the caller but does not expose the resistance solver.
_KLAYOUT_DRIVER = '''\
import json
from pathlib import Path
import sys
sys.dont_write_bytecode = True
sys.path.insert(0, checkout)
import pya
from generators.digital.rcx import native

native.extract.application_version(pya.Application.instance().version())
job = json.loads(Path('resistance.json').read_text())
tech = native.spice_writer.metal_technology()
for layer in tech['layers'].values():
    layer['resistance'] *= job['factors'][layer['type']]
results = {}
for case, request in job['coupons'].items():
    results[case] = {}
    for name, records in request['regions'].items():
        regions = {layer: pya.Region([pya.Polygon.from_s(p) for p in items]) for layer, items in records.items()}
        pins = {pin: [(layer, pya.Point(*xy)) for layer, xy in points]
                for pin, points in request['pins'][name].items()}
        results[case][name] = native.resistance(pya, regions, pins, request['vertices'][name], tech)
Path('native-resistance.json').write_text(json.dumps(results, allow_nan=False))
'''


def _native_results(corpus, tech, factors, prefix, work):
    import klayout.db as db
    from generators.digital.rcx import spef, wire
    from generators.pex import capacitance, coefficients, solve_layout, spice_writer

    app = _tool(prefix, 'klayout')
    if not app.is_file():
        raise ValueError('Native RCX correlation requires the pinned KLayout application')
    native_tech = spice_writer.metal_technology()
    dbu = native_tech['dbu_nm']
    layers = {level: metal.name for level, metal in enumerate(tech.metals, 1)}
    jobs, fields, inventories = {}, {}, {}
    volume = {'conductor': float(factors.metal_sheet_r_multiplier), 'via': float(factors.via_r_per_cut_multiplier)}
    for coupon in corpus:
        regions, pins, vertices, logical = {}, {}, {}, {}
        for index, route in enumerate(coupon.routes):
            name = f'n{index}'
            regions[name] = {layers[run.level]: db.Region(db.Box(*(round(n / dbu) for n in run.rect)))
                             for run in route}
            for run in route[:-1]:
                via = tech.vias[run.level - 1]
                half = via.size / 2 / dbu
                regions[name][via.name] = db.Region(db.Box(*map(round, (-half, -half, half, half))))
            pins[name] = {'A': [(layers[route[0].level], db.Point(round(route[0].left / dbu),
                                                                    round(route[0].y / dbu)))],
                          'Z': [(layers[route[-1].level], db.Point(round(route[-1].right / dbu),
                                                                      round(route[-1].y / dbu)))]}
            records = [(layers[run.level], *(round(n / dbu) for n in run.rect)) for run in route]
            vertices[name] = wire.segment_sites(records, pins[name], db)
            logical[name] = spef.LogicalNet('signal', (spef.Terminal('A', 'I'), spef.Terminal('Z', 'O')))
        jobs[coupon.name] = wire.resistance_request(regions, pins, vertices, pdk=ROOT, corner=factors.selector,
                                                    result=work / 'native-resistance.json')
        fields[coupon.name] = {**spice_writer.region_request(regions, db.Region(), 0, native_tech, 'VSS'),
                               'audit_area': True}
        inventories[coupon.name] = spef.Inventory(coupon.name, logical)
    (work / 'resistance.json').write_text(json.dumps(dict(factors=volume, coupons=jobs), allow_nan=False))
    driver = work / 'resistance.py'
    driver.write_text(_KLAYOUT_DRIVER)
    _run_tool([app, '-b', '-r', driver, '-rd', f'checkout={ROOT}'], work)
    resistances = json.loads((work / 'native-resistance.json').read_text())

    # Batch the same native field requests as the shipped routed extractor,
    # keeping its intermediates out of the checkout and sharing solved sections.
    provider = coefficients.Coefficients()
    provider.collect()
    for request in fields.values():
        args = solve_layout.geometry(request, provider)
        capacitance.extract(*args)
    provider.finish(max(1, min(5, job_budget() - 1)))
    output = {}
    for name, request in fields.items():
        field = solve_layout.calculate(request, provider=provider, jobs=1)
        nets, mutuals, _ = wire.assemble(inventories[name], resistances[name], request, field, factors, dbu)
        output[name] = {net: (fsum(r.ohms for r in network.resistors), Capacitance(
            fsum(c.farads for c in network.ground),
            fsum(c.farads for c in mutuals if net in (c.a[0], c.b[0])))) for net, network in nets.items()}
    return output


def _stats(biases):
    signed_max = max(biases, key=abs)
    return dict(max_abs_pct=abs(signed_max), signed_at_max_abs_pct=signed_max,
                mean_signed_pct=fsum(biases) / len(biases))


def _compare(analytic, native):
    by_coupon = {}
    for coupon, nets in analytic.items():
        results = {}
        for net, (res, cap, fvm) in nets.items():
            native_res, native_cap = native[coupon][net]
            res_bias = _bias(res, native_res)
            if abs(res_bias) > MAX_RES_ERROR:
                raise ValueError(f'res_correlation_exceeded: {coupon}/{net} vs native RCX, {res_bias:.9g}%')
            delta = _cap_delta(cap, native_cap)
            if delta > MAX_NATIVE_ERROR:
                raise ValueError(f'cap_correlation_exceeded: {coupon}/{net} vs native RCX, {delta:.9g}%')
            results[net] = dict(r_ohm=res, native_r_ohm=native_res, r_native_bias_pct=res_bias,
                                c_gnd_F=cap.ground, c_c_F=cap.mutual, c_total_F=cap.total,
                                fvm_c_gnd_F=fvm.ground, fvm_c_c_F=fvm.mutual, fvm_c_total_F=fvm.total,
                                native_c_gnd_F=native_cap.ground, native_c_c_F=native_cap.mutual,
                                native_c_total_F=native_cap.total,
                                c_total_fvm_bias_pct=_bias(cap.total, fvm.total),
                                c_total_native_bias_pct=_bias(cap.total, native_cap.total),
                                c_c_native_bias_pct=_bias(cap.mutual, native_cap.mutual))
        by_coupon[coupon] = results
    return by_coupon


def _live_inputs(tech, coupons, work):
    """Write the full kit LEF and DEF for the isolated wires and via routes."""
    dbu = tech.dbu_per_nm
    units = dbu * NM_PER_UM
    pins, nets, width_rules = [], [], []
    extent = max(run.right for coupon in coupons for run in coupon.routes[0])
    spacing = round((extent + 2 * ISOLATED_UM * NM_PER_UM) * dbu)
    for index, coupon in enumerate(coupons, 1):
        name = coupon.name
        route = coupon.routes[0]
        first, last = route[0], route[-1]
        lower, upper = tech.metals[first.level - 1], tech.metals[last.level - 1]
        offset = index * spacing
        start, end = (offset + round(value * dbu) for value in (first.left, last.right))
        # Both arms of a via coupon are collinear in the native reference geometry.
        horizontal = len(route) == 2 or first.level % 2
        a = (start, offset) if horizontal else (offset, start)
        z = (end, offset) if horizontal else (offset, end)
        for port, mode, metal, (x, py) in ((name + '_a', 'INPUT', lower, a), (name + '_z', 'OUTPUT', upper, z)):
            half = round(metal.widths[0] * dbu / 4)
            box = f'( {-half} {-half} ) ( {half} {half} )'
            pins.append(f'- {port} + NET {name} + DIRECTION {mode} + USE SIGNAL + PORT + LAYER {metal.name} {box}\n'
                        f'  + PLACED ( {x} {py} ) N ;')
        ndr = ''
        if first.width != lower.widths[0]:
            layers = ' '.join(f'+ LAYER {m.name} WIDTH {round((first.width if m == lower else m.widths[0]) * dbu)}'
                              for m in tech.metals)
            width_rules.append(f'- {name}_width {layers} ;')
            ndr = f' + NONDEFAULTRULE {name}_width'
        ea, ez = (round(value * dbu) for value in (first.left_pad, last.right_pad))
        routing = f'{lower.name} ( {a[0]} {a[1]} {ea} )'
        if len(route) == 2:
            alias = tech.vias[first.level - 1].name.upper() + '_H'
            lower_pad, upper_pad = (round(value * dbu) for value in (first.right_pad, last.left_pad))
            routing += f' ( {offset} {offset} {lower_pad} ) {alias} NEW {upper.name} ( {offset} {offset} {upper_pad} )'
        nets.append(f'- {name} ( PIN {name}_a ) ( PIN {name}_z ){ndr}\n'
                    f'  + ROUTED {routing} ( {z[0]} {z[1]} {ez} ) ;')
    bound = (len(coupons) + 1) * spacing
    design = ['VERSION 5.8 ;', 'DIVIDERCHAR "/" ;', 'BUSBITCHARS "[]" ;', 'DESIGN correlation ;',
              f'UNITS DISTANCE MICRONS {units} ;', f'DIEAREA ( 0 0 ) ( {bound} {bound} ) ;',
              f'NONDEFAULTRULES {len(width_rules)} ;', *width_rules, 'END NONDEFAULTRULES',
              f'PINS {len(pins)} ;', *pins, 'END PINS', f'NETS {len(nets)} ;', *nets, 'END NETS', 'END DESIGN']
    (work / 'zpdk45.tech.lef').write_text(generate_tech_lef(), encoding='ascii')
    (work / 'correlation.def').write_text('\n'.join(design) + '\n', encoding='ascii')


def _extract_openroad(prefix, tech, data, coupons, work):
    app = _tool(prefix, 'openroad')
    if not app.is_file():
        return dict(version=None, status='not_available')
    version = _run_tool([app, '-version'], work).strip()
    if not version:
        raise ValueError('Pinned OpenROAD returned no version')
    _live_inputs(tech, coupons, work)
    (work / 'correlation.rules').write_bytes(data)
    spef = validate_openrcx_spef_path(work / 'correlation.openrcx.spef')
    spef.unlink(missing_ok=True)
    script = work / 'correlation.tcl'
    script.write_text('''\
if {![llength [info commands define_process_corner]] || ![llength [info commands extract_parasitics]]} {
    puts ZPDK45_OPENRCX_UNSUPPORTED
    exit
}
read_lef zpdk45.tech.lef
read_def correlation.def
define_process_corner -ext_model_index 0 correlation
extract_parasitics -ext_model_file correlation.rules -version 2.0
write_spef ''' + spef.name + '''
puts ZPDK45_OPENRCX_PARSED
''', encoding='ascii')
    log = _run_tool([app, '-threads', '1', '-exit', script], work)
    if 'ZPDK45_OPENRCX_UNSUPPORTED' in log.splitlines():
        return dict(version=version, status='unsupported')
    if 'ZPDK45_OPENRCX_PARSED' not in log.splitlines() or not spef.is_file():
        raise ValueError(f'OpenROAD extraction did not complete: {log.strip()}')
    # This fixture is uncoupled. The SPEF reader checks the *D_NET total
    # against the *CAP rows and normalizes the declared units to fF and ohms.
    wires = read_spef(spef.read_text(encoding='ascii')).wires
    if set(wires) != {coupon.name for coupon in coupons}:
        raise ValueError('OpenROAD SPEF net inventory differs from the routed coupons')
    nets = {}
    for name, wire in wires.items():
        resistance = fsum(ohms for _, _, ohms in wire.resistors)
        total = fsum(wire.capacitors.values()) / FF_PER_F
        if resistance <= 0 or total <= 0:
            raise ValueError(f'OpenROAD SPEF has no positive resistance or capacitance on {name}')
        nets[name] = dict(r_ohm=resistance, c_total_F=total)
    return dict(version=version, status='parsed', spef_nets=len(nets), nets=nets)


def _live_openroad(prefix, tech, data, coupons, reference, work):
    report = _extract_openroad(prefix, tech, data, coupons, work)
    report.update(
        resistance_scope='min_width_only',
        openroad_scope=(
            'isolated minimum-width wires (no same-layer neighbour and no metal on another layer above or below) '
            'and 1×/1× minimum-width via routes (arms 128 wire widths long)'
        ),
        known_binary_limitations=[
            'OpenRCX 2.0 calcRes0 uses the minimum-width RESOVER table for wider wire resistance.',
            'OpenRCX 2.0 capacitance on via routes that are not 1× on both metals depends on which end drives '
            'the net and reads up to 22.5% low (straight single-via routes, '
            'including −18.8% on 4×/4× equal-width vias).',
            'Native v1.5 RCX remains canonical for wide wires and for every via route that is not 1× on both metals.',
            'The rules switch the OpenRCX diagonal model off, so OpenROAD ignores signal wires on other layers '
            'that run parallel to a wire. A minimum-width wire over or under minimum-pitch parallel wires reads '
            '14% to 31% low against native RCX two layers apart and up to 56% low on adjacent layers. '
            'Native v1.5 RCX remains canonical for every net with signal wires on another layer above or below it.',
        ],
    )
    if report['status'] != 'parsed':
        return report
    for coupon in coupons:
        in_scope = all(run.width == tech.metals[run.level - 1].widths[0] for run in coupon.routes[0])
        row = report['nets'][coupon.name]
        native_r, native_cap = reference[coupon.name]['n0']
        native_c = native_cap.total
        r_bias, c_bias = _bias(row['r_ohm'], native_r), _bias(row['c_total_F'], native_c)
        if in_scope and abs(r_bias) > MAX_RES_ERROR:
            raise ValueError(f'openroad_res_correlation_exceeded: {coupon.name}, {r_bias:+.9g}% '
                             f'({row["r_ohm"]:.9g} vs {native_r:.9g} ohm)')
        if abs(c_bias) > MAX_NATIVE_ERROR:
            raise ValueError(f'openroad_cap_correlation_exceeded: {coupon.name}, {c_bias:+.9g}% '
                             f'({row["c_total_F"]:.9g} vs {native_c:.9g} F)')
        row.update(r_in_scope=in_scope, native_r_ohm=native_r, native_c_total_F=native_c,
                   r_native_bias_pct=r_bias, c_total_native_bias_pct=c_bias)
    return report


def correlate_with_native_rcx(rules_path, *, tools_prefix=None):
    """Verify and parse the sealed model, then evaluate the FVM and native benchmarks."""
    path = Path(rules_path)
    data, raw = path.read_bytes(), _inputs()
    seal = _verified_manifest(path, data, raw)
    tech = _technology(raw)
    model = _parse_rules(data, len(tech.metals))
    if model.corner != seal['corner']:
        raise ValueError('OpenRCX corner differs from the rules manifest')
    factors = _corner(raw, model.corner)
    corpus = tuple(_coupons(tech))
    _check_resistance(model, tech, factors)
    analytic = _reference_and_model(model, tech, factors, corpus)
    _check_plane_tables(model, tech, factors, seal['mesh_convergence_max_pct'])
    prefix = Path(tools_prefix or os.environ.get('TOOLS_PREFIX') or Path(sys.executable).parent.parent).resolve()
    live_vias = tuple(_via_coupons(tech, minimum_width=True))
    live_wires = tuple(coupon for coupon in corpus if coupon.name.endswith('_isolated'))
    with TemporaryDirectory(prefix='openrcx-correlation-') as name:
        work = Path(name)
        native = _native_results((*corpus, *live_vias), tech, factors, prefix, work)
        results = _compare(analytic, native)
        live = _live_openroad(prefix, tech, data, (*live_wires, *live_vias), native, work)
    metrics = ('r_native_bias_pct', 'c_total_fvm_bias_pct', 'c_total_native_bias_pct', 'c_c_native_bias_pct')
    layers = {}
    for layer in (*(metal.name for metal in tech.metals), 'via'):
        prefix = layer if layer == 'via' else layer + '_'
        selected = [net for name, nets in results.items() if name.startswith(prefix)
                    for net in nets.values()]
        layers[layer] = dict(nets=len(selected), **{metric: _stats([net[metric] for net in selected])
                                                  for metric in metrics})
    return dict(corner=model.corner, mesh_convergence_max_pct=seal['mesh_convergence_max_pct'],
                layers=layers, nets=results, openroad=live)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    generate = commands.add_parser('generate', help='write and seal an OpenRCX rules file')
    generate.add_argument('rules', type=Path)
    generate.add_argument('--corner', choices=SELECTORS, default='typ')
    correlate = commands.add_parser('correlate', help='evaluate a sealed file against the field and native extractors')
    correlate.add_argument('rules', type=Path)
    correlate.add_argument('--tools-prefix', type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == 'generate':
            result = generate_openrcx_rules(args.rules, args.corner)
        else:
            result = correlate_with_native_rcx(args.rules, tools_prefix=args.tools_prefix)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(2, f'{error}\n')
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
