#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Exercise the shipped typical HVT models and guards with pinned ngspice."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

from collections import Counter
from functools import lru_cache
import os
import random
import re
import tempfile

ROOT = Path(__file__).resolve().parents[3]

from checks.common import main
from checks.models import libraries
from checks.models.grid.readers import convergence, symmetry
from checks.models.junction.layout import measure as measure_layout
from checks.models.live_spice import LiveSimulator
from checks.schematic.installed import LIBRARIES, validate_kit
from generators.pcells.contracts import load_contracts
from models.fit.hvt import library
from models.fit.spice import MeasurementError


# Required probe identities are independent of the deck's wrdata requests.
SOURCE_PROBES = ('i(vs_m_unit)', 'i(vs_m_direct)', 'i(vs_m_exchanged)',
                 'i(vs_x_drawn)', 'i(vs_x_exchanged)')
GEOMETRY_PROBES = tuple(
    f'@{instance}[{field}]'
    for instance in ('m_unit', 'm_direct', 'm_exchanged',
                     'm.x_drawn.m1', 'm.x_exchanged.m1', 'm.x_override.m1')
    for field in ('w', 'l', 'nf', 'm', 'as', 'ad', 'ps', 'pd')
)


class HeaderOnlyPointTable(MeasurementError):
    def __init__(self, name, columns):
        super().__init__('header-only output ' + name)
        self.name = name
        self.shape = (0, columns)


class LibrarySimulator(LiveSimulator):
    """Use the fit's terminal probes and extraction methods on installed SPICE models."""

    def __init__(self, work, includes, *, wrappers=None):
        super().__init__(option='hvt', scratch=work, execution_log=work/'ngspice.jsonl')
        self.executable = str(Path(os.environ['TOOLS_PREFIX'])/'bin/ngspice')
        self.includes = includes
        self.wrappers = wrappers
        self._point_columns = None

    def _invoke(self, command, *, kind, **kwargs):
        process = super()._invoke(command, kind=kind, **kwargs)
        self.simulator_log = process.stdout + process.stderr
        if self._point_columns is not None and kind == 'bench' and process.returncode == 0:
            # Inspect each header while the shared simulator's scratch files exist.
            for name in self._point_columns:
                path = kwargs['cwd']/name
                if not path.is_file():
                    continue
                with path.open('rb') as table:
                    columns = tuple(table.readline().decode('ascii', errors='replace').split())
                    if columns and not any(row.strip() for row in table):
                        raise HeaderOnlyPointTable(name, len(columns))
                    self._point_columns[name] = columns
        return process

    def execute_point(self, deck):
        self._point_columns = {'geometry.dat': (), 'source.dat': ()}
        try:
            return self.execute(deck, list(self._point_columns)), self._point_columns
        finally:
            self._point_columns = None

    def execute(self, deck, outputs=(), allow_error=False):
        data = super().execute(deck, outputs, allow_error)
        if outputs and not allow_error:
            verdict = convergence(0, self.simulator_log, data, required=outputs)
            if verdict['verdict'] != 'PASS':
                raise ValueError('ngspice convergence: ' + ' '.join(verdict['diagnostics']))
        return data

    def circuit(self, polarity, parameters, devices, *args, **kwargs):
        lines = super().circuit(polarity, {}, devices, *args, **kwargs)
        # Replace the inline fit model. Preserve the requested geometry, signed
        # sources, AC excitations and terminal exchange of the original bench.
        lines[1] = '\n'.join(self.includes)
        if self.wrappers:
            for i, line in enumerate(lines):
                if re.match(r'^m\d+ ', line):
                    words = line.split()
                    words[0] = 'x' + words[0][1:]
                    words[5] = self.wrappers[polarity]
                    lines[i] = ' '.join(words)
        return lines


@lru_cache(maxsize=128)
def drawn_totals(device, w, length, nf):
    row = measure_layout(device, float(w), int(nf), length=float(length))
    totals = {}
    for terminal, values in row['totals'].items():
        key = terminal.lower()
        totals['a'+key] = values['area_um2'] * 1e-12
        totals['p'+key] = (values['gate_um'] + values['isolation_um']) * 1e-6
    return totals


class SourceCurrentShapeError(AssertionError):
    """The operating point did not provide the required source-current table."""

    expected_shape = (1, 1 + len(SOURCE_PROBES))  # One row, including the scale.

    def __init__(self, model, point, shape):
        super().__init__(f'{model} {point}: source.dat expected shape {self.expected_shape}, '
                         f'observed shape {shape}')


def probe_differences(names, expected):
    counts = Counter(names)
    missing = [name for name in expected if name not in counts]
    unexpected = [name for name in counts if name not in expected]
    repeated = [name for name, count in counts.items() if count > 1]
    if missing or unexpected or repeated:
        return (f'missing probes {missing}, unexpected probes {unexpected}, '
                f'repeated probes {repeated}')


class SourceCurrentNameError(AssertionError):
    """The operating-point header does not identify the probes in scoring order."""

    def __init__(self, model, point, names):
        detail = (probe_differences(names, SOURCE_PROBES) or
                  f'expected probe order {SOURCE_PROBES}, observed {names}')
        super().__init__(f'{model} {point}: source.dat probe identities: {detail}')


def check_source_currents(source, columns, model, point):
    if source.shape != SourceCurrentShapeError.expected_shape:
        raise SourceCurrentShapeError(model, point, source.shape)
    names = columns[1:]
    if names != SOURCE_PROBES:
        raise SourceCurrentNameError(model, point, names)
    unit, *parallel = abs(source[0, 1:])
    reference = unit * float(point['M'])
    if reference == 0 or symmetry(parallel, [reference]*len(parallel))['verdict'] != 'PASS':
        raise ValueError(f'{model} {point}: M scaling or source/drain exchange: {parallel}')


class GeometryShapeError(AssertionError):
    expected_shape = (1, 1 + len(GEOMETRY_PROBES))  # One row, including the scale.

    def __init__(self, model, point, shape):
        super().__init__(f'{model} {point}: geometry.dat expected shape {self.expected_shape}, '
                         f'observed shape {shape}')


class GeometryNameError(AssertionError):
    """The operating-point header does not identify each required geometry probe."""


def check_geometry(geometry, columns, expected, model, point):
    import numpy as np

    if geometry.shape != GeometryShapeError.expected_shape:
        raise GeometryShapeError(model, point, geometry.shape)
    label = f'{model} {point}: geometry.dat'
    if columns[:1] != ('g',):
        raise GeometryNameError(f"{label} expected leading scale 'g', observed {columns[:1]}")
    names = columns[1:]
    detail = probe_differences(names, GEOMETRY_PROBES)
    if detail:
        raise GeometryNameError(f'{label} probe identities: {detail}')
    np.testing.assert_allclose(geometry[0, 1:], [expected[name] for name in names],
                               rtol=1e-12, atol=0, err_msg=label)


def check_point(sim, contract, point, *, controls=None):
    """Read back BSIM inputs and compare signed, independently probed source currents."""
    model = contract['spice_model']
    w, length, nf, m = (point[key] for key in ('W', 'L', 'NF', 'M'))
    width_m, length_m = float(w * nf) * 1e-9, float(length) * 1e-9
    totals = drawn_totals(model, w, length, nf)
    sign = 1 if model.startswith('n') else -1
    lines = ['HVT geometry and terminal exchange', *sim.includes,
             '.options reltol=1e-7 abstol=1e-18 vntol=1e-9', '.temp 27',
             f'vg g 0 {sign}', f'vd d 0 {sign}']
    swapped = {key: totals[other] for key, other in
               [('as', 'ad'), ('ad', 'as'), ('ps', 'pd'), ('pd', 'ps')]}
    override = {key: 2 * value for key, value in totals.items()}
    # The private BSIM instance must expose the same effective inputs as a
    # direct M. Different explicit totals distinguish forwarding from defaults.
    variants = [('m_unit', 1, False, totals), ('m_direct', m, False, totals),
                ('m_exchanged', m, True, swapped), ('x_drawn', m, False, None),
                ('x_exchanged', m, True, swapped), ('x_override', m, False, override)]
    expected, probes = {}, []
    for name, multiplier, exchanged, supplied in variants:
        guarded = name.startswith('x')
        inner = 'm.' + name + '.m1' if guarded else name
        source = 's_' + name
        pins = f'{source} g d' if exchanged else f'd g {source}'
        target = contract['spice_wrapper'] if guarded else model
        terms = ' '.join(f'{k}={v:.17g}' for k, v in (supplied or {}).items())
        lines += [f'v{source} {source} 0 0', f'{name} {pins} 0 {target} w={width_m:.17g} '
                  f'l={length_m:.17g} nf={nf} m={multiplier} {terms}']
        fields = dict(w=width_m, l=length_m, nf=int(nf), m=int(multiplier), **(supplied or totals))
        expected.update((f'@{inner}[{key}]', value) for key, value in fields.items())
        if name != 'x_override':
            probes.append(f'i(v{source})')
    vectors = list(expected)
    lines += ['.control', 'set wr_singlescale', 'set wr_vecnames', 'set numdgt=17',
              'op', 'wrdata geometry.dat ' + ' '.join(vectors),
              'wrdata source.dat ' + ' '.join(probes)]
    try:
        data, headers = sim.execute_point(sim.finish(lines))
    except HeaderOnlyPointTable as exc:
        error = GeometryShapeError if exc.name == 'geometry.dat' else SourceCurrentShapeError
        raise error(model, point, exc.shape) from exc
    geometry = data['geometry.dat']
    geometry_columns = headers['geometry.dat']
    check_geometry(geometry, geometry_columns, expected, model, point)
    source = data['source.dat']
    source_columns = headers['source.dat']
    check_source_currents(source, source_columns, model, point)
    if controls is not None:
        controls['missing_x_exchanged'] = check_missing_source_current(
            source, source_columns, model, point)
        controls['duplicate_x_drawn'] = check_duplicate_source_probe(
            source, source_columns, model, point)
        controls['duplicate_x_drawn_width'] = check_duplicate_geometry_probe(
            geometry, geometry_columns, expected, model, point)
    return source, source_columns


def check_missing_source_current(source, columns, model, point):
    try:
        check_source_currents(source[:, :-1].copy(), columns[:-1], model, point)
    except SourceCurrentShapeError as exc:
        diagnostic = str(exc)
    else:
        raise AssertionError(
            f'{model} {point}: source.dat negative control accepted a missing x_exchanged reading')
    check_source_currents(source, columns, model, point)
    return diagnostic


def check_duplicate_source_probe(source, columns, model, point):
    # Replace the exchanged name in the emitted header and keep the readings.
    duplicate = columns[:-1] + ('i(vs_x_drawn)',)
    try:
        check_source_currents(source, duplicate, model, point)
    except SourceCurrentNameError as exc:
        diagnostic = str(exc)
    else:
        raise AssertionError(
            f'{model} {point}: source.dat negative control accepted a repeated i(vs_x_drawn)')
    check_source_currents(source, columns, model, point)
    return diagnostic


def check_duplicate_geometry_probe(geometry, columns, expected, model, point):
    # Change only the override width name in a copy of the emitted header.
    drawn_width, override_width = '@m.x_drawn.m1[w]', '@m.x_override.m1[w]'
    duplicate = tuple(drawn_width if name == override_width else name for name in columns)
    try:
        check_geometry(geometry, duplicate, expected, model, point)
    except GeometryNameError as exc:
        diagnostic = str(exc)
    else:
        raise AssertionError(
            f'{model} {point}: geometry.dat negative control accepted a repeated {drawn_width}')
    check_geometry(geometry, columns, expected, model, point)
    return diagnostic


def check_guards(executable, work, contract, path):
    model = contract['spice_wrapper']
    args = (model, path, 'tt', model, contract['parameters'])
    cases = list(libraries.guard_cases(*args))
    # Total width is on-grid while the width of each of two fingers is not.
    bounds = contract['parameters']
    point = {k: spec['min'] for k, spec in bounds.items()}
    point.update(W=point['W'] + bounds['W']['grid']/2, NF=2)
    cases.append(libraries.Case(model+'-per-finger-grid', path, 'tt', model,
                                libraries.spice_params(model, point), 'refused',
                                refusal='zpdk45_refuse_wf_off_grid'))
    cases.extend(c for c in libraries.geometry_cases(*args) if c.expected == 'refused')
    runner = libraries.Runner(executable, work)
    rows = [runner.run(case) for case in cases]
    for row in rows:
        if row['observed'] != 'refused' or not row['refusal_bound']:
            raise ValueError(f"{row['name']}: expected diagnostic {row['required_refusal']}")
    return {r['name']: r['required_refusal'] for r in rows}


def run(work):
    work = Path(tempfile.mkdtemp(prefix='run-', dir=work))
    libdir = ROOT/'build/pdk'/LIBRARIES
    includes = [f'.lib "{libdir/name}" tt' for name in (library.DIRECT, library.GUARDED)]
    sim = LibrarySimulator(work, includes)
    sim.version()
    validate_kit(ROOT, work)
    for name, content in library.render().items():
        if (ROOT/'models/lib'/name).read_bytes() != content.encode():
            raise AssertionError('HVT library differs from qualified records: ' + name)
    result, controls = {}, {}
    cards = library.endpoints()
    contracts = load_contracts()
    from models.fit.log.hvt.n.solve import physical as n_physical, PHYSICAL_CHECKS
    from models.fit.log.hvt.p.fit import physical as p_physical
    for p in 'np':
        contract = contracts[p+'fet_hvt']
        points = libraries.samples(contract['parameters'], random.Random(libraries.SEED))
        for index, point in enumerate(points):
            check_point(sim, contract, point, controls=controls if p == 'n' and index == 0 else None)
        refusals = check_guards(sim.executable, work, contract, libdir/library.GUARDED)
        checks = (n_physical(sim, {}, cards[p]) if p == 'n' else p_physical(sim, cards[p], {}))
        if checks.keys() != set(PHYSICAL_CHECKS) or any(c['verdict'] != 'PASS' for c in checks.values()):
            raise ValueError(f"{p}MOS physical qualification: " +
                             str([k for k, c in checks.items() if c['verdict'] != 'PASS']))
        result[p] = dict(points=len(points), refusals=refusals,
                         physical={k: {f: v for f, v in row.items() if f != 'gate'}
                                   for k, row in checks.items()})
    return dict(
        counts=dict(geometries=sum(row['points'] for row in result.values()),
                    refusals=sum(len(row['refusals']) for row in result.values()),
                    physical_checks=sum(len(row['physical']) for row in result.values()),
                    negative_controls=len(controls)),
        tool_versions=dict(ngspice='44.2'),
        polarities=result,
        negative_controls=controls,
        limit='gm/Is excludes only the Vds = 0 line',
    )


if __name__ == '__main__':
    raise SystemExit(main('models/hvt/nominal', run))
