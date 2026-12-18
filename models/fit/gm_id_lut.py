# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Generate and query deterministic single-finger MOS design tables from ngspice.
Biases are polarity-normalized. Current, gm and gds are intrinsic; Cgg is the terminal AC value. Undefined is NaN."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse, contextlib, os, stat, subprocess, tempfile
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from itertools import batched, groupby, product
from math import ulp
import numpy as np
from models.fit import config
from models.fit.holdout_vault import canonical_json, parse_json
from models.fit.v40_pipeline import AC_FREQUENCY, BatchEvaluator, Bias, Card, FAMILIES, TEMPERATURE_DEFAULT, model_text
from tools.strict_io import DIRECTORY_FLAGS, _open_directory, atomic_write_file, private_parent, safe_path

AXES, AXES_5D = ('W', 'L', 'Vgs', 'Vds'), ('W', 'L', 'Vgs', 'Vds', 'Vbs')
UNITS = {'W': 'm', 'L': 'm', 'Vgs': 'V', 'Vds': 'V', 'Vbs': 'V', 'gm_id': '1/V', 'id_w': 'A/m',
         'gm_gds': '1', 'ft': 'Hz', 'cgg_w': 'F/m', 'vdsat': 'V', 'vth': 'V'}
CORNERS, BATCH_MODES = ('tt', 'ss', 'ff', 'sf', 'fs'), ('pointwise', 'dc_alter')
ROOT = Path(__file__).resolve().parents[2]
LIBRARY = ROOT / 'models/lib/v40/zpdk45_v40_corner.lib'
CAPABILITIES = ROOT / 'examples/analog/bundle_sizing/capabilities.json'


def unsupported(limit_id, detail):
    """Return the one refusal record; limit_id must be declared in capabilities.json."""
    limits = parse_json(CAPABILITIES.read_bytes())['limits']
    return {'status': 'UNSUPPORTED', 'limit_id': limit_id, 'limit': limits[limit_id], 'detail': detail}


def qualification_limit(family, corner, temperature_c, quantity=None, vdd=1.0):
    """Return the limit_id that puts a family and condition outside its qualification."""
    option = family.rsplit('_', 1)[1]
    if quantity in ('flicker_noise', 'noise', 'thermal_noise'):
        return ('ANA-HVT-NOISE' if option == 'hvt' else
                'ANA-FLICKER-NOISE' if quantity == 'flicker_noise' else 'ANA-NOISE-NOT-TABULATED')
    if option == 'hvt' and quantity == 'ft':
        return 'ANA-HVT-FT'
    off_nominal = option != 'core' and (corner, temperature_c) != ('tt', 27.0) or option == 'hvt' and vdd != 1.0
    return f'ANA-{option.upper()}-PVT' if off_nominal else None


def _outside_bias_domain(family, vgs, vds, vbs):
    option = family.rsplit('_', 1)[1]
    limit = {'hvt': 1.0, 'thkox': 1.8}.get(option, np.inf)
    return max(vgs, vds) - vbs > limit + 1e-12


@dataclass(frozen=True)
class SealedCard:
    """One family at one corner of the shipped corner library, simulated as users do."""
    family: str
    library: Path = LIBRARY
    corner: str = 'tt'

    def __post_init__(self):
        object.__setattr__(self, 'library', Path(self.library).resolve())
        if self.family not in FAMILIES or self.corner not in CORNERS:
            raise ValueError(f'unknown family or corner: {self.family!r} {self.corner!r}')
        if not self.library.is_file() or set('"\n') & set(str(self.library)):
            raise ValueError(f'unusable model library {self.library}')


def identity(card):
    """What a table records about its card: library and corner, or the parameter digest."""
    if isinstance(card, SealedCard):
        return {'corner': card.corner, 'library_sha256': sha256(card.library.read_bytes()).hexdigest()}
    return {'card_sha256': sha256(canonical_json(dict(card.parameters))).hexdigest()}


def _axis(values, name):
    axis = np.asarray(values, dtype='<f8')
    if axis.ndim != 1 or not axis.size or not np.isfinite(axis).all() or np.any(np.diff(axis) <= 0):
        raise ValueError(f'{name} must be a nonempty, finite, strictly increasing grid')
    return axis


def _deck(card, temperature_c, points):
    """Return model lines and, per point, source lines, instance line, device and setup commands."""
    number, thick = config.spice_number, card.family.endswith('_thkox')
    sign = 1 if card.family[0] == 'n' else -1
    sealed = isinstance(card, SealedCard)
    if sealed:
        head = [f'.temp {number(temperature_c)}', f'.lib "{card.library}" {card.corner}']
        model = card.family + ('_x' if thick else '')
    else:
        head = ['.options wnflag=1', f'.temp {number(temperature_c)}', model_text((card,))]
        model = card.instance_model
    parts = []
    for i, point in enumerate(points):
        point.validate(card.family)
        name = f'{"x" if thick else "m"}{i}'
        sources = [f'vd{i} d{i} 0 {number(sign * point.vds)}', f'vg{i} g{i} 0 {number(sign * point.vgs)} ac 1',
                   f'vs{i} s{i} 0 0', f'vb{i} b{i} 0 {number(sign * point.vbs)}']
        device = f'm.{name}.m1' if thick else name
        explicit_junction = any(point.junction_geometry)
        geometry = point.spice_geometry(junction=not sealed or (not thick and explicit_junction))
        instance = f'{name} d{i} g{i} s{i} b{i} {model} {geometry}'
        setup = []
        if sealed and thick and explicit_junction:
            # The shipped wrapper derives its geometry and has no override parameters.
            for pin, value in zip(('ad', 'as', 'pd', 'ps'), point.junction_geometry, strict=True):
                source = f'vgeom{i}{pin}'
                sources.append(f'{source} {source[1:]} 0 {number(value)}')
                setup.append(f'alter {device} {pin} = @{source}[dc]')
        parts.append((sources, instance, device, setup))
    return head, parts


def _collect(vectors, reads):
    """Read (op plot, device, AC plot, gate source) tuples into arrays."""
    def scalar(plot, vector):
        for name in (vector, f'i({vector})', f'v({vector})'):
            if name in plot and plot[name].shape == (1,):
                return plot[name][0]
        raise ValueError(f'missing scalar {vector} in ngspice raw data')

    return {**{name: np.array([scalar(op, f'@{device}[{name}]') for op, device, _, _ in reads]) for name in vectors},
            'cgg_terminal': np.array([-scalar(ac, f'i({gate})').imag / (2 * np.pi * AC_FREQUENCY)
                                      for _, _, ac, gate in reads])}


def _simultaneous(evaluator, card, points, vectors, temperature_c):
    """Pointwise reference for library cards: one independent instance per bias point."""
    head, parts = _deck(card, temperature_c, points)
    names = ' '.join(f'@{device}[{name}]' for name in vectors for _, _, device, _ in parts)
    lines = [*head, *(line for sources, instance, _, _ in parts for line in (*sources, instance))]
    setup = [cmd for _, _, _, commands in parts for cmd in commands]
    op, ac = evaluator.run('\n'.join(lines), [
        *setup, 'save all ' + names, 'op', 'write op.raw ' + names, f'ac lin 1 {AC_FREQUENCY:g} {AC_FREQUENCY:g}',
        'write gate.raw ' + ' '.join(f'i(vg{i})' for i in range(len(points)))], ['op.raw', 'gate.raw'])
    return _collect(vectors, [(op, device, ac, f'vg{i}') for i, (_, _, device, _) in enumerate(parts)])


def measure_short_circuit_ft(card, point, *, temperature_c=TEMPERATURE_DEFAULT,
                             frequency_hz=(1., 1e12), evaluator=None):
    """Measure the first falling unity crossing of |Id/Ig| in Hz at one bias.

    The gate is driven with AC 1 V. The ideal DC supplies AC-ground the drain,
    source and bulk. The crossing is interpolated on the log-frequency axis.
    """
    start, stop = map(config.spice_number, frequency_hz)
    lower, upper = float(start), float(stop)
    if not 0 < lower < upper:
        raise ValueError('fT sweep requires positive, increasing frequencies')
    head, [(sources, instance, _, setup)] = _deck(card, temperature_c, (point,))
    # A decade sweep can overshoot or undershoot the stop. Solve both bounds
    # explicitly and keep only the decade samples strictly between them.
    sweep, first, last = (evaluator or BatchEvaluator()).run('\n'.join([*head, *sources, instance]), [
        *setup, f'ac dec 100 {start} {stop}', 'write gain.raw i(vd0) i(vg0)',
        f'ac lin 1 {start} {start}', 'write first.raw i(vd0) i(vg0)',
        f'ac lin 1 {stop} {stop}', 'write last.raw i(vd0) i(vg0)'], ['gain.raw', 'first.raw', 'last.raw'])
    samples = _axis(sweep['frequency'].real, 'fT sweep frequencies')
    # ngspice's decimal conversion can round a requested endpoint by a few ULPs.
    endpoints = ((first['frequency'], lower), (last['frequency'], upper))
    if samples[0] <= 0 or any(
        sample.shape != (1,) or not np.isfinite(sample[0]) or sample[0].imag != 0
        or sample[0].real <= 0 or abs(sample[0].real - bound) > 4 * ulp(bound)
        for sample, bound in endpoints
    ):
        raise ValueError('Invalid short-circuit sweep frequencies')
    inside = (lower < samples) & (samples < upper)
    frequency = np.r_[lower, samples[inside], upper]
    drain, gate = (np.r_[first[key], sweep[key][inside], last[key]] for key in ('i(vd0)', 'i(vg0)'))
    with np.errstate(divide='ignore', invalid='ignore', over='ignore'):
        gain = np.abs(drain / gate)
    if not np.isfinite(gain).all():
        raise ValueError('Nonfinite short-circuit current gain')
    crossings = np.flatnonzero((gain[:-1] >= 1) & (gain[1:] <= 1) & (gain[:-1] > gain[1:]))
    if not crossings.size:
        raise ValueError('No falling unity short-circuit current-gain crossing in sweep')
    i = crossings[0]
    left, right = frequency[i:i + 2]
    log_left, log_right = np.log([left, right])
    fraction = (gain[i] - 1) / (gain[i] - gain[i + 1])
    return float(np.clip(np.exp(log_left + fraction * (log_right - log_left)), left, right))


def _dc_alter(evaluator, card, points, vectors, temperature_c):
    """One transistor of the one geometry in points, stepped by alter. alter rounds a decimal unlike the netlist
    reader, so it copies each voltage from an unconnected source: results equal the pointwise ones bit for bit."""
    head, [(first, instance, device, setup)] = _deck(card, temperature_c, points[:1])
    names = ' '.join(f'@{device}[{name}]' for name in vectors)
    commands, outputs, values = [*setup, 'save ' + names + ' i(vg0)'], [], {}
    for i, point in enumerate(points):
        point.validate(card.family)
        for pin, value in (('g', point.vgs), ('d', point.vds), ('b', point.vbs)):
            index = values.setdefault(config.spice_number((1 if card.family[0] == 'n' else -1) * value), len(values))
            commands.append(f'alter v{pin}0 dc = @vq{index}[dc]')
        commands += ['op', f'write op{i}.raw {names}', f'ac lin 1 {AC_FREQUENCY:g} {AC_FREQUENCY:g}',
                     f'write ac{i}.raw i(vg0)', 'destroy all']
        outputs += [f'op{i}.raw', f'ac{i}.raw']
    holders = [f'vq{index} q{index} 0 {value}' for value, index in values.items()]
    plots = evaluator.run('\n'.join([*head, *first, *holders, instance]), commands, outputs)
    return _collect(vectors, [(op, device, ac, 'vg0') for op, ac in batched(plots, 2)])


def measure_points(evaluator, card, points, *, temperature_c=TEMPERATURE_DEFAULT,
                   vectors=('id', 'gm', 'gds'), batch_mode='pointwise', batch_size=256):
    """Measure operating points and terminal Cgg in either batch mode, in input order."""
    if batch_mode not in BATCH_MODES:
        raise ValueError(f'batch mode must be one of {BATCH_MODES}')
    batch_size = min(batch_size, 768 // len(vectors))  # ngspice drops a save/write line of much over 768 vectors.
    if batch_mode == 'dc_alter':
        parts = [_dc_alter(evaluator, card, group, vectors, temperature_c) for _, same in
                 groupby(points, key=lambda p: (p.w, p.l, p.junction_geometry)) for group in batched(same, 1024)]
    else:
        parts = [_simultaneous(evaluator, card, batch, vectors, temperature_c) if isinstance(card, SealedCard) else
                 evaluator.measure(card, batch, temperature_c=temperature_c, vectors=vectors, ac_gate=True)
                 for batch in batched(points, batch_size)]
    result = {name: np.concatenate([part[name] for part in parts]) for name in (*vectors, 'cgg_terminal')}
    if not all(np.isfinite(value).all() for value in result.values()):
        raise ValueError('nonfinite MOS measurement')
    return result


def _quantities(card, op, width):
    gm, drain, gds, cgg = op['gm'], np.abs(op['id']), op['gds'], op['cgg_terminal']
    if np.any(cgg <= 0):
        raise ValueError('gm/Id requires positive terminal Cgg')
    on, missing = drain != 0, np.full_like(gm, np.nan)
    ft = np.where(on & (not card.family.endswith('_hvt')), gm / (2 * np.pi * cgg), np.nan)
    result = {'gm_id': np.divide(gm, drain, out=missing.copy(), where=on), 'id_w': drain / width, 'ft': ft,
              'cgg_w': cgg / width, 'gm_gds': np.divide(gm, gds, out=missing.copy(), where=on & (gds != 0))}
    result.update((name, np.abs(op[name]) if name == 'vdsat' else op[name]) for name in ('vdsat', 'vth') if name in op)
    return result


def generate_lut(path, card, w, l, vgs, vds, *, vbs=None, temperature_c=TEMPERATURE_DEFAULT,
                 evaluator=None, batch_size=256, batch_mode='pointwise', manifest_digest=None):
    """Write a 4D .npz (Vbs = 0), or 5D (adds vdsat, vth) when vbs is a grid; return its canonical metadata."""
    names, grids = (AXES, (w, l, vgs, vds)) if vbs is None else (AXES_5D, (w, l, vgs, vds, vbs))
    axes = tuple(_axis(values, name) for name, values in zip(names, grids, strict=True))
    if axes[2][0] < 0 or axes[3][0] < 0 or (vbs is not None and axes[4][-1] > 0):
        raise ValueError('gm/Id tables require forward Vgs, Vds and reverse (Vbs <= 0) normalized biases')
    points = [Bias(*map(float, point)) for point in product(*axes)]
    vectors = ('gm', 'id', 'gds') + (() if vbs is None else ('vdsat', 'vth'))
    op = measure_points(evaluator or BatchEvaluator(), card, points, temperature_c=temperature_c, vectors=vectors,
                        batch_mode=batch_mode, batch_size=batch_size)
    shape = tuple(len(axis) for axis in axes)
    arrays = dict(zip(names, axes, strict=True))
    arrays.update((name, np.asarray(values, dtype='<f8').reshape(shape)) for name, values in
                  _quantities(card, op, np.repeat(axes[0], len(points) // shape[0])).items())
    if any(np.any(np.isinf(array)) for array in arrays.values()):
        raise ValueError('infinite LUT value')
    metadata = {'schema_version': 1, 'simulator': 'ngspice-44.2', 'family': card.family, 'axes': list(names),
        'temperature_c': float(temperature_c), **identity(card),
        **({'unsupported': {'ft': 'ANA-HVT-FT'}} if card.family.endswith('_hvt') else {}),
        'arrays': {name: {'shape': list(array.shape), 'unit': UNITS[name], 'dtype': '<f8',
                          'sha256': sha256(array.tobytes(order='C')).hexdigest()} for name, array in arrays.items()}}
    # Keep the original metadata bytes when reproducing an older manifest seal.
    if manifest_digest is None or manifest_digest != sha256(canonical_json(metadata)).hexdigest():
        metadata['ft_definition'] = 'gm / (2*pi*Cgg) quasi-static approximation'
    metadata['sha256'] = sha256(canonical_json(metadata)).hexdigest()
    np.savez(buffer := BytesIO(), **arrays, metadata=np.frombuffer(canonical_json(metadata), dtype=np.uint8))
    atomic_write_file(path, buffer.getvalue())
    return metadata


class Table:
    """A verified table with fail-closed interpolation. L is a choice, never interpolated."""

    def __init__(self, path):
        with np.load(path, allow_pickle=False) as data:
            self.metadata = parse_json(data['metadata'].tobytes())
            self.arrays = {name: data[name] for name in self.metadata['arrays']}
        unsigned = {key: value for key, value in self.metadata.items() if key != 'sha256'}
        if sha256(canonical_json(unsigned)).hexdigest() != self.metadata['sha256'] or any(
                sha256(self.arrays[name].tobytes()).hexdigest() != entry['sha256']
                for name, entry in self.metadata['arrays'].items()):
            raise ValueError(f'{path}: table differs from its recorded digests')
        for name in {'gm_id', 'gm_gds', 'ft'} & self.arrays.keys():  # Older tables hold 0 at Id = 0.
            self.arrays[name] = np.where(self.arrays['id_w'] == 0, np.nan, self.arrays[name])
        self.family, self.corner = self.metadata['family'], self.metadata.get('corner', 'tt')
        self.temperature_c = self.metadata['temperature_c']
        self.axes = [self.arrays[name] for name in self.metadata['axes']]

    def query(self, quantity, w, l, vgs, vds, vbs=0.0):
        """Return {'status': 'OK', 'value': float} or an UNSUPPORTED record, never a filler zero."""
        if limit := qualification_limit(self.family, self.corner, self.temperature_c, quantity):
            return unsupported(limit, f'{self.family} {self.corner} {quantity}')
        return self.interpolate(quantity, w, l, vgs, vds, vbs)

    def interpolate(self, quantity, w, l, vgs, vds, vbs=0.0):
        """The numerical part of query, without the family qualification gate."""
        if quantity not in self.arrays or quantity in self.metadata['axes']:
            raise ValueError(f'unknown table quantity {quantity!r}')
        if _outside_bias_domain(self.family, vgs, vds, vbs):
            return unsupported('ANA-BIAS-DOMAIN', 'gate or drain to body above the device bias limit')
        if len(self.axes) == 4 and vbs != 0:
            return unsupported('ANA-LUT-BOUNDS', 'a 4D table holds Vbs = 0 only')
        weights = []
        for name, axis, x in zip(AXES_5D, self.axes, (w, l, vgs, vds, vbs)):
            slack = 1e-9 * max(abs(axis[0]), abs(axis[-1]), 1e-9)
            if not axis[0] - slack <= x <= axis[-1] + slack:
                return unsupported('ANA-LUT-BOUNDS', f'{name}={x:g} outside [{axis[0]:g}, {axis[-1]:g}]')
            near = int(np.argmin(np.abs(axis - x)))
            if abs(axis[near] - x) <= slack:
                weights.append(((near, 1.0),))
                continue
            if name == 'L':
                return unsupported('ANA-LUT-BOUNDS', f'L={x:g} is not a tabulated length')
            high = int(np.searchsorted(axis, x))
            t = float((x - axis[high - 1]) / (axis[high] - axis[high - 1]))
            weights.append(((high - 1, 1 - t), (high, t)))
        corners = list(product(*weights))
        values = np.array([self.arrays[quantity][tuple(i for i, _ in corner)] for corner in corners])
        share = np.array([np.prod([t for _, t in corner]) for corner in corners])
        if not np.isfinite(values).all():
            return unsupported('ANA-UNDEFINED-ZERO-ID', f'{quantity} is undefined next to this bias')
        log = quantity == 'id_w' and np.all(values > 0)  # Current is near exponential below threshold.
        return {'status': 'OK', 'value': float(np.exp(share @ np.log(values)) if log else share @ values)}


def verify_inclusion(table, card, evaluator=None, *, samples=256, seed=45):
    """Record errors against live ngspice at held-out points; sampled maxima, not a proof over the domain."""
    if card.family != table.family or identity(card) != {key: table.metadata.get(key) for key in identity(card)}:
        raise ValueError('the card is not the one the table was generated from')
    if limit := qualification_limit(table.family, table.corner, table.temperature_c):
        raise ValueError(f'cannot verify inclusion for {table.family} {table.corner}: {limit}')
    quantities = set(table.arrays) - set(table.metadata['axes']) - set(table.metadata.get('unsupported', {}))
    if not quantities:
        raise ValueError('the table has no quantities to verify')
    random, drawn, axes = np.random.default_rng(seed), {}, table.axes
    free = (axes[0], axes[2], axes[3], axes[4] if len(axes) == 5 else np.zeros(1))
    if any(len(axis) < 2 for axis in free[:len(axes) - 1]):  # L is never interpolated; 4D has no Vbs.
        raise ValueError('no off-grid interior point exists: a single-value W, Vgs, Vds or Vbs axis')
    for _ in range(100 * samples):
        w, vgs, vds, vbs = point = [float(random.uniform(axis[0], axis[-1])) for axis in free]
        w = point[0] = round(w / 2.5e-9) * 2.5e-9
        inside = all(len(axis) == 1 or axis[0] < x < axis[-1] and np.abs(axis - x).min() > 1e-9 * np.abs(axis).max()
                     for axis, x in zip(free, point))
        if inside and not _outside_bias_domain(table.family, vgs, vds, vbs):
            drawn[Bias(w, float(random.choice(axes[1])), vgs, vds, vbs)] = None
        if len(drawn) == samples:
            break
    else:
        raise ValueError(f'cannot draw {samples} distinct off-grid interior points from this grid')
    points = sorted(drawn, key=lambda p: (p.w, p.l))
    vectors = ('gm', 'id', 'gds', 'vdsat', 'vth')
    op = measure_points(evaluator or BatchEvaluator(), card, points, temperature_c=table.temperature_c, vectors=vectors)
    live = _quantities(card, op, np.array([p.w for p in points]))
    saturated = ((np.array([p.vds for p in points]) >= live['vdsat'] + 0.05)
                 & (live['gm_id'] >= 5) & (live['gm_id'] <= 25))
    errors = {}
    for name in sorted(quantities):
        found = [table.query(name, p.w, p.l, p.vgs, p.vds, p.vbs) for p in points]
        relative = np.array([abs(r['value'] / live[name][i] - 1) if r['status'] == 'OK' and live[name][i] else np.nan
                             for i, r in enumerate(found)])
        if not np.isfinite(relative).any():
            raise ValueError(f'no valid inclusion evaluations for {name}')
        errors[name] = {}
        for region, mask in (('all', True), ('saturated', saturated)):
            kept = relative[mask & np.isfinite(relative)]
            errors[name][region] = {'count': int(kept.size), **({} if not kept.size else {
                'max_relative': float(kept.max()), 'p95_relative': float(np.quantile(kept, 0.95))})}
    receipt = {'schema_version': 1, 'table_sha256': table.metadata['sha256'], 'family': table.family,
               'corner': table.corner, 'samples': samples, 'seed': seed, 'errors': errors}
    return {**receipt, 'sha256': sha256(canonical_json(receipt)).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name, text in (('card', 'JSON: family and parameters, or family, library and corner'),
                       ('grid', 'JSON axes in SI units, or gmid5d_grid.json'), ('output', 'output .npz file')):
        parser.add_argument(name, type=Path, help=text)
    parser.add_argument('--temperature-c', type=float, default=TEMPERATURE_DEFAULT)
    parser.add_argument('--batch-mode', choices=BATCH_MODES, default='pointwise')
    parser.add_argument('--verify-inclusion', action='store_true', help='write <output>.inclusion.json')
    parser.add_argument('--check-manifest', action='store_true', help='require the digest in the grid file')
    args = parser.parse_args()
    try:
        card = (Card if 'parameters' in (record := parse_json(args.card.read_bytes())) else SealedCard)(**record)
        grid = parse_json(args.grid.read_bytes())
        axes = grid['grids'][card.family.rsplit('_', 1)[1]] if 'grids' in grid else grid
        if set(axes) - set(AXES_5D):
            raise ValueError(f'unknown grid axes: {sorted(set(axes) - set(AXES_5D))}')
        if not (out_path := safe_path(args.output, allow_missing=True)).name:
            raise ValueError('Expected an output file name')
        finals = [out_path, *([safe_path(Path(f'{out_path}.inclusion.json'), allow_missing=True)]
                              if args.verify_inclusion else [])]  # An unused receipt name is not validated.
        with _open_directory(out_path.parent) as parent_fd:
            private_parent(parent_fd)  # Refuse a shared parent before anything is generated or replaced.
            with tempfile.TemporaryDirectory(prefix='.stage-', dir=out_path.parent) as stage:  # Checks, then publish.
                stage_fd = os.open(Path(stage).name, DIRECTORY_FLAGS, dir_fd=parent_fd)
                try:
                    expected = (grid.get('tables', {}).get(f'{card.family}.{card.corner}')
                                if args.check_manifest and isinstance(card, SealedCard) else None)
                    metadata = generate_lut(Path(stage, 'table'), card, *(axes[name] for name in AXES), vbs=axes.get(
                        'Vbs'), temperature_c=args.temperature_c, batch_mode=args.batch_mode,
                        manifest_digest=expected)
                    if args.check_manifest and metadata['sha256'] != expected:
                        raise ValueError(f'table digest {metadata["sha256"]} differs from the grid manifest')
                    if args.verify_inclusion:  # Stage and sync the receipt too: only then does any output change.
                        receipt = canonical_json(verify_inclusion(Table(Path(stage, 'table')), card)) + b'\n'
                        atomic_write_file(Path(stage, 'receipt'), receipt)
                    for final in finals:
                        with contextlib.suppress(FileNotFoundError):
                            if not stat.S_ISREG(os.stat(final.name, dir_fd=parent_fd, follow_symlinks=False).st_mode):
                                raise ValueError('an output is not a regular file; nothing was replaced')
                    private_parent(parent_fd)
                    for source, final in zip(('table', 'receipt'), finals):
                        os.replace(source, final.name, src_dir_fd=stage_fd, dst_dir_fd=parent_fd)
                    os.fsync(parent_fd)
                finally:
                    os.close(stage_fd)
    except (ValueError, KeyError, TypeError, OverflowError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
