# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Staged BSIM4 fitting, candidate model emission and live qualification."""
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import cache
from itertools import combinations, product
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from types import MappingProxyType

import numpy as np
from scipy.optimize import least_squares

from . import config
from .holdout_vault import canonical_json, in_optimization, optimization_scope, parse_json

FAMILIES = ('nfet_core', 'pfet_core', 'nfet_hvt', 'pfet_hvt', 'nfet_thkox', 'pfet_thkox')
STAGES = (
    ('vth0', 'k1', 'k2', 'dvt0', 'dvt1', 'dvt2', 'nfactor', 'voff', 'cdsc'),
    ('dsub', 'eta0', 'etab', 'pdiblc1', 'pdiblc2', 'pclm'),
    ('u0', 'ua', 'ub', 'uc', 'rdsw', 'prwg', 'vsat'),
    ('cgso', 'cgdo', 'cjs', 'cjd', 'cjsws', 'cjswd', 'cjswgs', 'cjswgd', 'moin'),
    ('ute', 'kt1', 'kt1l', 'kt2', 'kf', 'af', 'ef', 'ntnoi',
     'aigc', 'bigc', 'cigc', 'pigcd', 'agidl'),
)
FIXED = MappingProxyType({'level': 54, 'version': 4.8, 'capmod': 2, 'xpart': 0.5,
                          'binunit': 1, 'igcmod': 1, 'igbmod': 1})
BIN_SWITCH = 0.72e-6
TEMPERATURE_DEFAULT = 27.0
AC_FREQUENCY = 1e6
NOISE_FREQUENCY = 1e4
BOLTZMANN = 1.380649e-23
NOISE_LIMIT = 0.01
CHARGE_LIMIT = 1e-5
SYMMETRY_LIMIT = 1e-6
DOMINANCE_LIMIT = 0.1
TERMINALS = 'gdsb'
CAPACITANCES = tuple('c' + row + column for row, column in product(TERMINALS, repeat=2))
CHARGES = tuple('q' + terminal for terminal in TERMINALS)
LEAKAGE = {
    'subthreshold_channel': ('id',),
    'gate_tunneling': ('igcs', 'igcd', 'igs', 'igd', 'igb'),
    'junction': ('ibd', 'ibs'),
    'gidl_gisl': ('igidl', 'igisl'),
}
LEAKAGE_VECTORS = tuple(vector for vectors in LEAKAGE.values() for vector in vectors)


def _family(family):
    if family not in FAMILIES:
        raise ValueError(f'unknown MOS family {family!r}')
    return family[0], family.endswith('_thkox')


@cache
def geometry(family):
    """Return fitting endpoints in metres from the device declarations."""
    polarity, thkox = _family(family)
    if not thkox:
        option = 'svt' if family.endswith('_core') else 'hvt'
        return MappingProxyType(config.model_spec(polarity, option)[1].copy())
    path = config.ROOT / 'devices/thkox' / f'{family}.json'
    parameters = parse_json(path.read_bytes())['parameters']
    result = config._spice_range({'W': parameters['W'], 'L': {
        'min': min(parameters['L']['values']), 'max': max(parameters['L']['values'])}})
    return MappingProxyType(result)


def parameter_bounds(family):
    """Return lower and upper physical coordinates and the search transform."""
    polarity, thkox = _family(family)
    result = {name: config.BOUNDS[name][:3] for stage in STAGES for name in stage
              if name in config.BOUNDS}
    lower, upper, scale = result['vth0']
    if polarity == 'p':
        result['vth0'] = (-upper, -lower, scale)
        result['vsat'] = (result['vsat'][0], 1e5, 'linear')
    # Project-value search boxes for the additional coordinates.
    result.update(dsub=(0.55, 1.45, 'linear'), agidl=(1e-18, 1e-2, 'log'),
                  ntnoi=(0.1, 2.0, 'linear'))
    if thkox:
        result['u0_long'] = result['u0']
    return result


def validate_card(parameters, family='nfet_core', *, complete=False):
    """Validate supplied coordinates. A complete card explicitly activates GIDL."""
    _validate_parameters(parameters, family, complete=complete, native=False)


def _validate_parameters(parameters, family, *, complete, native):
    bounds = parameter_bounds(family)
    protected = {'vtho'} | {axis + name for axis in 'lwp' for name in (*bounds, 'vtho')}
    if native:
        # These length terms are used by the checked native models.
        if family == 'nfet_hvt':
            protected.discard('lnfactor')
        if family.endswith('_thkox'):
            protected.discard('lvth0')
    else:
        protected.update(geometry(family))
    for name, value in parameters.items():
        if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9_]*', name):
            raise ValueError(f'invalid BSIM4 parameter name {name!r}')
        config.spice_number(value)
        if name in protected or (name == 'u0_long' and (native or not family.endswith('_thkox'))):
            raise ValueError(f'{name} is controlled by the model form')
        if name in FIXED and value != FIXED[name]:
            raise ValueError(f'{name} must be {FIXED[name]}')
        if not native and name in bounds:
            low, high, _ = bounds[name]
            if not low <= value <= high:
                raise ValueError(f'{family} {name} must be in [{low}, {high}]')
    if native:
        if not (0 < parameters['lmin'] < parameters['lmax'] and 0 <= parameters['wmin'] < parameters['wmax']):
            raise ValueError('invalid native model bin bounds')
        # Native model bins can contain coefficients outside the optimizer's
        # search ranges. Their transport parameters still obey the builder box.
        if not 0 < parameters.get('vsat', 0) <= bounds['vsat'][1]:
            raise ValueError(f'{family} vsat outside the physical box')
        low, high, _ = bounds['dsub']
        if not low <= parameters.get('dsub', 0) <= high:
            raise ValueError(f'{family} dsub outside the physical box')
    if complete and not {'agidl', 'dsub', 'vsat'} <= parameters.keys():
        raise ValueError('complete cards require explicit agidl, dsub and vsat')
    if 'u0_long' in parameters and 'u0' not in parameters:
        raise ValueError('u0_long requires the short-bin u0')
    if complete and family.endswith('_thkox') and 'u0_long' not in parameters:
        raise ValueError('complete thick-oxide cards require both bin mobilities')


@dataclass(frozen=True)
class Card:
    family: str
    parameters: dict

    def __post_init__(self):
        snapshot = dict(self.parameters)
        object.__setattr__(self, 'parameters', MappingProxyType(snapshot))
        _validate_parameters(snapshot, self.family, complete=False, native=self.native)

    @property
    def native(self):
        """A complete set of bin bounds identifies a native model card."""
        return geometry(self.family).keys() <= self.parameters.keys()

    @property
    def instance_model(self):
        return f'{self.family}_x' if self.family.endswith('_thkox') else self.family


def validate_hoisted_lib(library):
    """Reject model declarations in any subcircuit and malformed nesting."""
    inside = False
    for line in library.splitlines():
        fields = line.lower().split()
        if not fields:
            continue
        directive = fields[0]
        if directive == '.subckt':
            if inside:
                raise ValueError('nested .subckt')
            inside = True
        elif directive == '.ends':
            if not inside:
                raise ValueError('.ends without .subckt')
            inside = False
        elif directive == '.model' and inside:
            raise ValueError('.model inside .subckt')
    if inside:
        raise ValueError('unterminated .subckt')


def _model(name, polarity, parameters):
    values = {key: config.spice_number(value) for key, value in sorted(parameters.items())}
    values['version'] = '4.8'
    return '\n'.join([f'.model {name} {polarity}mos (',
                      *(f'+ {key}={value}' for key, value in values.items()), '+ )'])


def _thkox_wrapper(name, limits, instance):
    return (f'.subckt {name} d g s b w={limits["wmin"]!r} l={limits["lmin"]!r}'
            ' ad=0 as=0 pd=0 ps=0\n'
            f'.if (w<{limits["wmin"]!r} || w>{limits["wmax"]!r}'
            f' || l<{limits["lmin"]!r} || l>{limits["lmax"]!r})\n'
            'Mreject d g s b zpdk45_refuse_thkox_fit_geometry\n.endif\n'
            f'{instance}\n.ends {name}')


def model_text(cards):
    """Render model definitions before any wrapper that references them."""
    cards = tuple(cards)
    names = [card.family for card in cards]
    if len(set(names)) != len(names):
        raise ValueError('duplicate MOS family')
    models, wrappers = [], []
    for card in cards:
        family, parameters = card.family, dict(card.parameters)
        polarity, thkox = _family(family)
        limits = dict(geometry(family))
        instance = f'M1 d g s b {family}.'
        terminals = ' w={w} l={l} ad={ad} as={as} pd={pd} ps={ps}'
        if card.native:
            models.append(_model(f'{family}.1', polarity, parameters | FIXED))
            if thkox:
                # The raw card already describes one bin, including its length limits.
                for axis in 'wl':
                    low, high = axis + 'min', axis + 'max'
                    limits[low] = max(limits[low], parameters[low])
                    limits[high] = min(limits[high], parameters[high])
                wrappers.append(_thkox_wrapper(card.instance_model, limits,
                                               instance + '1' + terminals))
            continue
        # ngspice bins have exclusive upper bounds.
        for key in ('lmax', 'wmax'):
            limits[key] = math.nextafter(limits[key], math.inf)
        values = {**parameters, **FIXED, **limits}
        if not thkox:
            models.append(_model(f'{family}.1', polarity, values))
            continue
        u0_long = values.pop('u0_long', None)
        short, long = dict(values, lmax=BIN_SWITCH), dict(values, lmin=BIN_SWITCH)
        factors = ['1', '1']
        if u0_long is not None:
            u0_short = parameters['u0']
            long['u0'] = u0_long
            anchor = (u0_short + u0_long) / 2
            switch = repr(BIN_SWITCH)
            # Each side reaches its own u0 at the outer endpoint. At the
            # switch, both effective mobilities equal anchor with zero slope.
            for i, (u0, outer) in enumerate(
                    ((u0_short, limits['lmin']), (u0_long, geometry(family)['lmax']))):
                ratio = anchor / u0
                factors[i] = f'{ratio!r}+({1-ratio!r})*pow((l-{switch})/({outer!r}-{switch}),2)'
        models.extend((_model(f'{family}.1', polarity, short), _model(f'{family}.2', polarity, long)))
        # ngspice's implicit bin lookup has a length tolerance at the switch.
        # Select the named bin and its mobility correction in the same branch.
        instances = [f'{instance}{i}{terminals} mulu0={{{factor}}}'
                     for i, factor in enumerate(factors, 1)]
        wrappers.append(_thkox_wrapper(card.instance_model, geometry(family),
                                      f'.if (l<{BIN_SWITCH!r})\n{instances[0]}\n.else\n{instances[1]}\n.endif'))
    library = '\n'.join([*models, *wrappers]) + '\n'
    validate_hoisted_lib(library)
    return library


def emit_library(cards, directory):
    """Emit a candidate TT library and a machine-readable model-form contract."""
    cards = tuple(cards)
    by_name = {card.family: card for card in cards}
    if set(by_name) != set(FAMILIES) or len(cards) != len(FAMILIES):
        raise ValueError('candidate must contain all six MOS families exactly once')
    cards = [by_name[name] for name in FAMILIES]
    for card in cards:
        validate_card(card.parameters, card.family, complete=True)
    library = '.lib tt\n.options wnflag=1\n' + model_text(cards) + '.endl tt\n'
    limits = {
        'schema_version': 1, 'fixed': dict(FIXED), 'fit_stages': STAGES,
        'families': {name: {'bounds': parameter_bounds(name), 'fit_geometry_m': dict(geometry(name)),
                            'thkox_switch_m': BIN_SWITCH if name.endswith('_thkox') else None}
                     for name in FAMILIES},
        'charge_relative_error_max': CHARGE_LIMIT,
        'gate_driven_sd_relative_error_max': SYMMETRY_LIMIT,
        'noise_fdt_relative_error_max': NOISE_LIMIT,
        'leakage_components': list(LEAKAGE),
        'undeclared_dominant_count_max': 0, 'dominance_threshold': DOMINANCE_LIMIT,
        'bounds_basis': 'project values',
    }
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'zpdk45_v40.lib').write_text(library, encoding='ascii')
    (directory / 'model_form_limits.json').write_bytes(canonical_json(limits) + b'\n')


@dataclass(frozen=True)
class Bias:
    """Single-finger geometry in metres and polarity-normalized biases in volts."""
    w: float
    l: float
    vgs: float
    vds: float
    vbs: float = 0.0
    ad: float = 0.0
    source_area: float = 0.0
    pd: float = 0.0
    ps: float = 0.0

    @property
    def junction_geometry(self):
        return self.ad, self.source_area, self.pd, self.ps

    def spice_geometry(self, *, junction=True):
        """Render the geometry fields of a SPICE instance."""
        number = config.spice_number
        args = f'w={number(self.w)} l={number(self.l)}'
        if junction:
            args += ''.join(f' {name}={number(value)}'
                            for name, value in zip(('ad', 'as', 'pd', 'ps'), self.junction_geometry, strict=True))
        return args

    def validate(self, family):
        junction = self.junction_geometry
        for value in (self.w, self.l, self.vgs, self.vds, self.vbs, *junction):
            config.spice_number(value)
        if min(junction) < 0:
            raise ValueError('junction areas and perimeters must be nonnegative')
        limits = geometry(family)
        if not (limits['wmin'] <= self.w <= limits['wmax']
                and limits['lmin'] <= self.l <= limits['lmax']):
            raise ValueError(f'{family} geometry outside fit domain')


@cache
def _pinned_ngspice(executable):
    banner = subprocess.run([executable, '-n', '-Dno_spinit', '--version'],
                            capture_output=True, text=True, timeout=10, check=True).stdout
    if not re.search(r'\bngspice-44\.2(?![\w.-])', banner):
        raise RuntimeError('pinned ngspice 44.2 is required')
    return executable


def _read_raw(path):
    header, delimiter, payload = path.read_bytes().partition(b'\nBinary:\n')
    if not delimiter:
        raise ValueError('missing ngspice binary raw payload')
    fields, delimiter, variables = header.decode('ascii').partition('\nVariables:\n')
    info = dict(line.split(': ', 1) for line in fields.splitlines() if ': ' in line)
    rows = [line.split() for line in variables.splitlines()]
    if (not delimiter or not {'No. Variables', 'No. Points', 'Flags'} <= info.keys()
            or any(len(row) < 3 or row[0] != str(i) for i, row in enumerate(rows))):
        raise ValueError('invalid ngspice raw header')
    count, points = int(info['No. Variables']), int(info['No. Points'])
    names = [row[1] for row in rows]
    dtype = {'real': '=f8', 'complex': '=c16'}.get(info['Flags'])
    if dtype is None or count <= 0 or len(names) != count or len(set(names)) != count or points <= 0:
        raise ValueError('invalid ngspice raw layout')
    data = np.frombuffer(payload, dtype=dtype).reshape(points, count)
    if not np.all(np.isfinite(data)):
        raise ValueError('nonfinite ngspice raw data')
    return dict(zip(names, data.T, strict=True))


class BatchEvaluator:
    """Evaluate simultaneous bias points with one pinned ngspice process per batch."""

    def __init__(self, executable=None, *, timeout=90):
        prefix = os.environ.get('TOOLS_PREFIX')
        self.executable = executable or os.environ.get('NGSPICE') or (
            Path(prefix) / 'bin/ngspice' if prefix else 'ngspice')
        self.timeout = timeout

    def run(self, circuit, commands, outputs):
        executable = shutil.which(self.executable)
        if executable is None:
            raise RuntimeError('pinned ngspice 44.2 is unavailable')
        spice = _pinned_ngspice(os.path.abspath(executable))
        env = dict(os.environ, OMP_THREAD_LIMIT='1', LC_ALL='C')
        if in_optimization():
            env['ZPDK45_OPT_LOOP'] = '1'
        with tempfile.TemporaryDirectory(prefix='zpdk45-v40-', dir='/dev/shm') as scratch:
            filename = Path(scratch) / 'batch.cir'
            filename.write_text('\n'.join(['ZPDK45 MOS evaluation', circuit, '.control',
                                           'set filetype=binary', *commands, 'quit', '.endc', '.end', '']),
                                encoding='ascii')
            result = subprocess.run([spice, '-n', '-Dno_spinit', '-b', filename.name],
                                    cwd=scratch, env=env, capture_output=True, text=True,
                                    timeout=self.timeout)
            log = result.stderr + result.stdout
            if result.returncode or re.search(
                    r'(?im)\b(?:error|fatal):|unknown parameter|unrecognized parameter|no such '
                    r'(?:vector|device|model)|not available or has zero length', log):
                raise RuntimeError(f'ngspice batch failed:\n{log[-4000:]}')
            return [_read_raw(Path(scratch) / output) for output in outputs]

    def measure(self, card, points, *, temperature_c=TEMPERATURE_DEFAULT, vectors=('id', 'gm', 'gds'),
                ac_gate=False, noise=False):
        """Return OP vectors, optional gate AC data and optional drain FDT data."""
        points, vectors = tuple(points), tuple(vectors)
        if not points or temperature_c <= -273.15:
            raise ValueError('valid temperature and at least one bias point are required')
        if not (vectors or ac_gate or noise):
            raise ValueError('at least one measurement is required')
        number = config.spice_number
        lines = ['.options wnflag=1', f'.temp {number(temperature_c)}', model_text((card,))]
        polarity, thkox = _family(card.family)
        sign = 1 if polarity == 'n' else -1
        instances = []
        for i, point in enumerate(points):
            point.validate(card.family)
            if noise and point.vds != 0:
                raise ValueError('FDT noise measurements require Vds = 0')
            lines += [f'vd{i} d{i} 0 {number(sign * point.vds)} ac {int(noise)}',
                      f'vg{i} g{i} 0 {number(sign * point.vgs)} ac {int(not noise)}',
                      f'vs{i} s{i} 0 0',
                      f'vb{i} b{i} 0 {number(sign * point.vbs)}']
            geometry_args = point.spice_geometry()
            pins = f'd{i} g{i} s{i} b{i}'
            if thkox:
                lines.append(f'x{i} {pins} {card.instance_model} {geometry_args}')
                instances.append(f'm.x{i}.m1')
            else:
                lines.append(f'm{i} {pins} {card.instance_model} {geometry_args}')
                instances.append(f'm{i}')
            if noise:
                lines.append(f'h{i} noise{i} 0 vd{i} 1')
        if any(not re.fullmatch(r'[a-z][a-z0-9]*', name) for name in vectors):
            raise ValueError('invalid operating point vector name')
        op_names = [f'@{device}[{name}]' for name in vectors for device in instances]
        commands = ['save all ' + ' '.join(op_names), 'op', 'write op.raw ' + ' '.join(op_names)]
        outputs = ['op.raw']
        if noise:
            # The noise source senses short-circuit current at vd. Drive the
            # same port at the noise frequency with gate, source and bulk AC-grounded.
            commands += [f'ac lin 1 {NOISE_FREQUENCY:g} {NOISE_FREQUENCY:g}', 'write drain.raw ' +
                         ' '.join(f'i(vd{i})' for i in range(len(points)))]
            outputs.append('drain.raw')
            for i in range(len(points)):
                commands += [f'noise v(noise{i}) vd{i} lin 1 {NOISE_FREQUENCY:g} {NOISE_FREQUENCY:g}',
                             f'write noise{i}.raw onoise_spectrum']
                outputs.append(f'noise{i}.raw')
        if ac_gate:
            if noise:
                for i in range(len(points)):
                    commands += [f'alter @vd{i}[acmag] = 0', f'alter @vg{i}[acmag] = 1']
            commands += [f'ac lin 1 {AC_FREQUENCY:g} {AC_FREQUENCY:g}', 'write gate.raw ' +
                         ' '.join(f'i(v{terminal}{i})' for terminal in 'gds' for i in range(len(points)))]
            outputs.append('gate.raw')
        op, *extra = self.run('\n'.join(lines), commands, outputs)

        def scalar(plot, vector):
            for name in (vector, f'i({vector})', f'v({vector})'):
                if name in plot and plot[name].shape == (1,):
                    return plot[name][0]
            raise ValueError(f'missing scalar {vector} in ngspice raw data')

        result = {name: np.array([scalar(op, f'@{device}[{name}]') for device in instances])
                  for name in vectors}
        if ac_gate:
            ac = extra.pop()
            for terminal in 'gds':
                result[f'c{terminal}g_terminal'] = np.array(
                    [-scalar(ac, f'i(v{terminal}{i})').imag / (2 * np.pi * AC_FREQUENCY)
                     for i in range(len(points))])
        if noise:
            drain = extra.pop(0)
            result['gds_terminal'] = np.array([-scalar(drain, f'i(vd{i})').real
                                                for i in range(len(points))])
            result['sid'] = np.square([scalar(plot, 'onoise_spectrum') for plot in extra])
        if not all(np.all(np.isfinite(value)) for value in result.values()):
            raise ValueError('nonfinite MOS measurement')
        return result


def _relative_max(error, scale):
    return float(np.max(np.abs(error) / np.maximum(scale, np.finfo(float).tiny)))


def check_cv(charge, capacitance, equilibrium, loops):
    """Check charge balance, positive self-capacitance and integrated loop closure.

    Matrices are dQ[row]/dV[column] in G, D, S, B order. Each loop has a
    matrix per quadrature node and its corresponding weighted dV vector.
    """
    charge = np.asarray(charge, dtype=float)
    capacitance = np.asarray(capacitance, dtype=float)
    equilibrium = np.asarray(equilibrium, dtype=bool)
    if (charge.ndim != 2 or charge.shape[1] != 4
            or capacitance.shape != (len(charge), 4, 4)
            or equilibrium.shape != (len(charge),) or not equilibrium.any()
            or not np.isfinite(charge).all() or not np.isfinite(capacitance).all()):
        raise ValueError('invalid C-V data or missing zero-Vds symmetry samples')
    if np.any(np.diagonal(capacitance, axis1=1, axis2=2) <= 0):
        raise ValueError('C-V requires positive self-capacitances')
    balance = _relative_max(charge.sum(axis=1), np.abs(charge).sum(axis=1))
    # Charge conservation gives zero column sums. Gauge invariance gives zero row sums.
    matrix_scale = np.abs(capacitance).sum(axis=(1, 2))[:, None]
    balance = max(balance, *(_relative_max(capacitance.sum(axis=axis), matrix_scale)
                             for axis in (1, 2)))
    source, drain = capacitance[equilibrium, 2, 0], capacitance[equilibrium, 1, 0]
    symmetry = _relative_max(source - drain, np.maximum(np.abs(source), np.abs(drain)))
    closure = []
    for matrices, steps in loops:
        changes = np.einsum('ijk,ik->ij', matrices, steps)
        if not len(changes) or not np.isfinite(changes).all() or not np.any(changes):
            raise ValueError('C-V loop must have a finite nonzero charge excursion')
        closure.append(_relative_max(changes.sum(axis=0), np.abs(changes).sum(axis=0)))
    if not closure:
        raise ValueError('C-V requires at least one closed bias loop')
    if max(balance, *closure) > CHARGE_LIMIT:
        raise ValueError(f'C-V charge conservation failed: balance={balance:g}, loop={max(closure):g}')
    if symmetry > SYMMETRY_LIMIT:
        raise ValueError(f'C-V gate-driven S/D symmetry failed: {symmetry:g}')
    return {'balance_relative_error': balance, 'loop_relative_error': max(closure),
            'sd_symmetry_relative_error': symmetry}


def _validate_cv_polygon(bias):
    centered = bias - bias[0]
    _, singular, basis = np.linalg.svd(centered, full_matrices=False)
    rank_slack = singular[0] * max(centered.shape) * np.finfo(float).eps
    if np.count_nonzero(singular > rank_slack) != 2:
        raise ValueError('C-V loop needs a two-dimensional bias excursion in one plane')

    polygon = centered @ basis[:2].T
    edges = list(zip(polygon, np.roll(polygon, -1, axis=0), strict=True))
    # Allow for rounding in the projection when testing collinear contact.
    extent = np.max(np.abs(polygon))
    slack = 8 * np.finfo(float).eps * extent

    def side(a, b, c):
        dx, dy = b - a
        x, y = c - a
        area = dx * y - dy * x
        return 0 if abs(area) <= slack * (abs(dx) + abs(dy) + abs(x) + abs(y)) else np.sign(area)

    for (i, (a, b)), (j, (c, d)) in combinations(enumerate(edges), 2):
        if j - i in (1, len(edges) - 1):
            continue
        if np.any(np.maximum(np.minimum(a, b), np.minimum(c, d)) >
                  np.minimum(np.maximum(a, b), np.maximum(c, d)) + slack):
            continue
        if side(a, b, c) * side(a, b, d) <= 0 and side(c, d, a) * side(c, d, b) <= 0:
            raise ValueError('C-V loop must not self-intersect')
    if math.fsum(a[0] * b[1] - a[1] * b[0] for a, b in edges) == 0:
        raise ValueError('C-V loop must enclose nonzero signed area')


def qualify_cv(evaluator, card, loops, equilibrium, *, temperature_c=TEMPERATURE_DEFAULT):
    """Measure intrinsic C-V on closed bias polygons and zero-Vds symmetry points.

    Supply the corners of each simple planar polygon in traversal order. The
    final corner connects back to the first. Eight-point Gauss-Legendre integration
    samples each edge with one live batch for the entire C-V qualification.
    """
    equilibrium = tuple(equilibrium)
    if any(point.vds != 0 for point in equilibrium):
        raise ValueError('C-V symmetry samples require Vds = 0')
    samples = list(equilibrium)
    nodes, weights = np.polynomial.legendre.leggauss(8)
    quadrature = []
    for corners in loops:
        corners = tuple(corners)
        if len(corners) < 3 or len(set(corners)) != len(corners):
            raise ValueError('each C-V loop needs at least three distinct corners')
        for corner in corners:
            corner.validate(card.family)
        first_corner = corners[0]
        if any((point.w, point.l, point.junction_geometry) !=
               (first_corner.w, first_corner.l, first_corner.junction_geometry) for point in corners):
            raise ValueError('C-V loop geometry must stay fixed')
        start = len(samples)
        steps = []
        bias = np.array([(p.vgs, p.vds, 0, p.vbs) for p in corners])
        _validate_cv_polygon(bias)
        for first, last in zip(bias, np.roll(bias, -1, axis=0), strict=True):
            half_step = (last - first) / 2
            midpoint = (first + last) / 2
            for node, weight in zip(nodes, weights, strict=True):
                vg, vd, _, vb = midpoint + node * half_step
                samples.append(replace(first_corner, vgs=vg, vds=vd, vbs=vb))
                steps.append(half_step * weight)
        quadrature.append((slice(start, len(samples)), steps))
    op = evaluator.measure(card, samples, temperature_c=temperature_c,
                           vectors=(*CHARGES, *CAPACITANCES), ac_gate=True)
    charge = np.column_stack([op[name] for name in CHARGES])
    caps = np.column_stack([op[name] for name in CAPACITANCES]).reshape(-1, 4, 4)
    audit = check_cv(charge, caps, np.arange(len(samples)) < len(equilibrium),
                     [(caps[where], steps) for where, steps in quadrature])
    if np.any(op['cgg_terminal'] <= 0):
        raise ValueError('C-V requires positive terminal Cgg')
    source, drain = (op[name][:len(equilibrium)] for name in ('csg_terminal', 'cdg_terminal'))
    symmetry = _relative_max(source - drain, np.maximum(np.abs(source), np.abs(drain)))
    if symmetry > SYMMETRY_LIMIT:
        raise ValueError(f'C-V terminal gate-driven S/D symmetry failed: {symmetry:g}')
    audit['sd_symmetry_relative_error'] = max(audit['sd_symmetry_relative_error'], symmetry)
    return audit


def check_noise_oracle(sid, gds, temperature_k):
    """Check the 1% FDT bound with PSD and real admittance at the same port and frequency."""
    sid, gds, temperature_k = np.broadcast_arrays(np.asarray(sid, dtype=float),
                                                   np.asarray(gds, dtype=float),
                                                   np.asarray(temperature_k, dtype=float))
    expected = 4 * BOLTZMANN * temperature_k * gds
    if (not sid.size or not np.isfinite(sid).all() or not np.isfinite(expected).all()
            or np.any(sid < 0) or np.any(gds <= 0) or np.any(temperature_k <= 0)
            or np.any(expected <= 0)):
        raise ValueError('invalid equilibrium noise data')
    delta = sid / expected - 1
    if np.any((sid < expected * (1 - NOISE_LIMIT)) | (sid > expected * (1 + NOISE_LIMIT))):
        raise ValueError(f'FDT noise oracle failed: maximum relative error {np.max(np.abs(delta)):g}')
    return delta


def qualify_stage5(evaluator, card, noise_probes, leakage_probes, dominance):
    """Check live noise and record four leakage mechanisms by bias and temperature.

    Each probe mapping associates a temperature in degrees Celsius with its
    sequence of Bias points. Leakage probes use off-state biases.
    """
    validate_card(card.parameters, card.family, complete=True)
    if not noise_probes or not leakage_probes:
        raise ValueError('Stage 5 requires both equilibrium noise and leakage probes')
    if not isinstance(dominance, DefaultDominanceLedger):
        raise ValueError('Stage 5 requires a default-dominance ledger')
    dominance.enforce()
    noise = {}
    for temp, biases in sorted(noise_probes.items()):
        op = evaluator.measure(card, biases, temperature_c=temp, vectors=(), noise=True)
        noise[temp] = check_noise_oracle(op['sid'], op['gds_terminal'], temp + 273.15).tolist()
    leakage = {}
    for temp, biases in sorted(leakage_probes.items()):
        op = evaluator.measure(card, biases, temperature_c=temp, vectors=LEAKAGE_VECTORS)
        leakage[temp] = {label: sum(np.abs(op[name]) for name in names).tolist()
                         for label, names in LEAKAGE.items()}
    return {'noise_relative_delta': noise, 'leakage_a': leakage,
            'undeclared_dominant_count': dominance.undeclared_dominant_count}


@dataclass(frozen=True)
class Sensitivity:
    parameter: str
    metric: str
    declared: bool
    sensitivity: float
    variance_fraction: float

    def __post_init__(self):
        if (not isinstance(self.parameter, str) or not self.parameter
                or not isinstance(self.metric, str) or not self.metric or type(self.declared) is not bool
                or not math.isfinite(self.sensitivity) or not 0 <= self.variance_fraction <= 1):
            raise ValueError('invalid assumption sensitivity')


@dataclass(frozen=True)
class DefaultDominanceLedger:
    """Normalized one-at-a-time variance fractions for each audited metric."""

    records: tuple[Sensitivity, ...]

    def __post_init__(self):
        records = tuple(self.records)
        if not all(isinstance(record, Sensitivity) for record in records):
            raise ValueError('dominance ledger requires sensitivity records')
        keys = {(record.parameter, record.metric) for record in records}
        if not keys or len(keys) != len(records):
            raise ValueError('dominance ledger needs distinct parameter and metric pairs')
        by_metric = defaultdict(list)
        for record in records:
            by_metric[record.metric].append(record)
        for metric, entries in by_metric.items():
            total = math.fsum(record.variance_fraction for record in entries)
            if total == 0 and all(record.sensitivity == 0 for record in entries):
                continue
            if not math.isclose(total, 1, rel_tol=4 * np.finfo(float).eps):
                raise ValueError(f'variance fractions for {metric} must sum to one or describe a constant metric')
        object.__setattr__(self, 'records', records)

    @property
    def undeclared_dominant_count(self):
        return len({record.parameter for record in self.records
                    if not record.declared and abs(record.sensitivity) > DOMINANCE_LIMIT})

    def enforce(self):
        if self.undeclared_dominant_count:
            raise ValueError(f'{self.undeclared_dominant_count} undeclared dominant BSIM4 defaults')


@dataclass(frozen=True)
class JacobianAudit:
    singular_values: tuple[float, ...]
    parameter_count: int
    rank: int
    condition_number: float | None
    tikhonov_condition_number: float
    tikhonov_weight: float


def audit_jacobian(jacobian, weight):
    """Audit the original and Tikhonov-augmented Jacobians in normalized coordinates."""
    matrix = np.asarray(jacobian, dtype=float)
    if (matrix.ndim != 2 or not matrix.size or not np.isfinite(matrix).all()
            or not math.isfinite(weight) or weight <= 0):
        raise ValueError('invalid Jacobian or Tikhonov weight')
    singular = np.linalg.svd(matrix, compute_uv=False)
    rank = int(np.count_nonzero(singular > np.finfo(float).eps * max(matrix.shape) * singular[0]))
    full_rank = rank == matrix.shape[1]
    low = singular[-1] if len(singular) == matrix.shape[1] else 0
    root = math.sqrt(weight)
    return JacobianAudit(tuple(float(x) for x in singular), matrix.shape[1], rank,
                         float(singular[0] / low) if full_rank else None,
                         float(np.hypot(singular[0], root) / np.hypot(low, root)), weight)


@dataclass(frozen=True)
class FitResult:
    card: Card
    jacobians: tuple[JacobianAudit, ...]
    training_max_abs_residual: tuple[float, ...]


def fit_stages(family, default_seeds, training, *, fixed=None, weight=1e-6, max_nfev=100,
               check_stage4=None):
    """Fit successive groups to residuals expressed in target-tolerance units.

    Provide one pure candidate-to-residual function per stage. Include only
    free coordinates in default_seeds, initialized from the BSIM4 defaults
    (project search bounds clip out-of-range defaults). Fixed project inputs
    are active from the first stage. Later stages leave earlier coordinates
    frozen. The final card must still satisfy each stage's training rows.
    """
    fixed = dict(fixed or {})
    bounds = parameter_bounds(family)
    stage_names = list(STAGES)
    if family.endswith('_thkox'):
        stage_names[2] += ('u0_long',)
    if (len(training) != len(stage_names) or set(default_seeds) - bounds.keys()
            or set(default_seeds) & fixed.keys() or not math.isfinite(weight) or weight <= 0):
        raise ValueError('invalid fit stages, coordinates or regularization')
    validate_card(fixed, family)
    if any(not callable(residuals) for residuals in training):
        raise ValueError('each fit stage needs a training residual function')
    for seed in default_seeds.values():
        config.spice_number(seed)

    def evaluate(residuals, parameters):
        values = np.asarray(residuals(Card(family, parameters)), dtype=float)
        if values.ndim != 1 or not values.size or not np.isfinite(values).all():
            raise ValueError('training residuals must be a nonempty finite vector')
        return values

    parameters = fixed.copy()
    audits = []
    with optimization_scope():
        for stage, stage_parameters in enumerate(stage_names, 1):
            names = tuple(name for name in stage_parameters if name in default_seeds)
            residuals = training[stage - 1]
            if names:
                limits = [bounds[name] for name in names]
                is_log = np.array([scale == 'log' for _, _, scale in limits])
                edges = np.array([(math.log(low), math.log(high)) if scale == 'log' else (low, high)
                                  for low, high, scale in limits])
                low, high = edges.T
                seeds = [min(max(default_seeds[name], bounds[name][0]), bounds[name][1]) for name in names]
                start = (np.array([math.log(x) if log else x for x, log in zip(seeds, is_log, strict=True)])
                         - low) / (high - low)

                def decode(position):
                    coordinates = low + (high - low) * position
                    values = {name: min(max(math.exp(x) if log else float(x), bounds[name][0]),
                                        bounds[name][1])
                              for name, x, log in zip(names, coordinates, is_log, strict=True)}
                    return {**parameters, **values}

                def objective(position):
                    return np.concatenate((evaluate(residuals, decode(position)),
                                           math.sqrt(weight) * (position - start)))

                result = least_squares(objective, start, bounds=(0, 1), max_nfev=max_nfev)
                if not result.success or np.max(np.abs(result.fun[:-len(names)])) > 1:
                    raise ValueError(f'Stage {stage} did not meet its training tolerances: {result.message}')
                audits.append(audit_jacobian(result.jac[:-len(names)], weight))
                parameters = decode(result.x)
            else:
                if set(stage_parameters) - fixed.keys():
                    raise ValueError(f'Stage {stage} has no free parameters')
                error = np.max(np.abs(evaluate(residuals, parameters)))
                if error > 1:
                    raise ValueError(f'Stage {stage} did not meet its training tolerances: {error:g}')
                # The fixed stage has no singular values or regularized spread.
                audits.append(JacobianAudit((), 0, 0, None, 1.0, weight))
            if stage == 4 and check_stage4 is not None:
                check_stage4(Card(family, parameters))
        final_errors = tuple(float(np.max(np.abs(evaluate(residuals, parameters))))
                             for residuals in training)
        for stage, error in enumerate(final_errors, 1):
            if error > 1:
                raise ValueError(f'final card misses Stage {stage} training tolerances: {error:g}')
    validate_card(parameters, family, complete=True)
    return FitResult(Card(family, parameters), tuple(audits), final_errors)


@dataclass(frozen=True)
class FamilyFit:
    default_seeds: dict
    training: tuple
    fixed: dict
    cv_loops: tuple
    cv_equilibrium: tuple
    noise_probes: dict
    leakage_probes: dict
    dominance_audit: object


def refit(problems, directory, *, evaluator=None):
    """Fit and qualify six families before emitting the candidate library."""
    if set(problems) != set(FAMILIES):
        raise ValueError('refit requires all six MOS families')
    evaluator = evaluator if evaluator is not None else BatchEvaluator()
    results = {}
    with optimization_scope():
        for family in FAMILIES:
            problem = problems[family]

            def check_cv_card(card):
                return qualify_cv(evaluator, card, problem.cv_loops, problem.cv_equilibrium)

            fit = fit_stages(family, problem.default_seeds, problem.training,
                             fixed=problem.fixed, check_stage4=check_cv_card)
            card = fit.card
            cv = check_cv_card(card)
            stage5 = qualify_stage5(evaluator, card, problem.noise_probes, problem.leakage_probes,
                                    problem.dominance_audit(card))
            results[family] = {'fit': fit, 'cv': cv, 'stage5': stage5}
    emit_library([result['fit'].card for result in results.values()], directory)
    return results
