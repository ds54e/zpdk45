# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Build, export and verify a sealed CLKBUF_X4 handoff."""

import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory, mkdtemp

from env.python_requirement import require_python

require_python()

from checks.common import ROOT
from checks.digital.sram_ctrl import physical
from checks.digital.sram_ctrl.routed_power import power_payload
from checks.liberty.sram_clock_views import DELAY_TEMPLATE, validate_rating
from generators.digital.liberty import writer
from generators.digital.liberty.config import CORNERS
from generators.digital.liberty.parse import LEX, Group, parse
from generators.digital.library import LIBERTY_PATH
from generators.digital.rcx.routed import json_text
from generators.digital.stdcells.generate import build as build_cell, cdl

MASTER = physical.DRIVER
WIRE_FF = physical.WIRE_LIMIT_FF
RATING_FF = physical.DRIVER_RATING_FF
MANIFEST = Path('handoff-manifest.json')
QUALIFICATION = Path('qualification.json')
PHYSICAL_RESULT = Path('physical/result.json')
PHYSICAL_VIEWS = {kind: Path('physical/pdk') / LIBERTY_PATH.parent / kind / f'{MASTER}.{kind}'
                  for kind in ('gds', 'lef', 'cdl')}
MODES = ('min', 'max')
TIMING_NAMES = {corner: {mode: f'zpdk45_clock_driver__{tag}__{mode}.lib' for mode in MODES}
                for corner, (_, _, tag) in CORNERS.items()}
TIMING_VIEWS = {name: Path('liberty') / name for names in TIMING_NAMES.values() for name in names.values()}
BASE_LIBERTY_NAMES = {f'zpdk45_std__{tag}__{mode}.lib' for _, _, tag in CORNERS.values() for mode in MODES}
PAYLOAD = {QUALIFICATION, PHYSICAL_RESULT, *PHYSICAL_VIEWS.values(), *TIMING_VIEWS.values()}
INVENTORY = PAYLOAD | {MANIFEST}
DIRECTORIES = {parent for path in INVENTORY for parent in path.parents} - {Path('.')}
BUILD_EVIDENCE = {PHYSICAL_RESULT, Path('electrical/result.json'), Path('grid/summary.json')}
POWER_RECORD = Path('power-record.json')
POWER_GROUPS = {'power_lut_template', 'leakage_power', 'internal_power'}
CELL_GROUPS = {'pin', 'pg_pin', 'leakage_power'}  # Anything else could declare a port or change a rail.
LIBRARY_UNITS = {'leakage_power_unit', 'time_unit', 'capacitive_load_unit',
                 'voltage_unit', 'current_unit', 'pulling_resistance_unit'}
AXIS_UNITS = (10**9, 10**12)  # ns per second, pF per farad
POWER_LOOKUPS = ((20, 4), (20, 25))  # Periodic qualification stimulus in ps and fF.
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# A FIFO could replace the inspected file before open.
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def _mode(path):
    try:
        return path.lstat().st_mode
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f'Cannot inspect path {path}: {exc}') from exc


def _path(path):
    path = Path(path).absolute()
    normalized = Path('/') / os.path.normpath(path).lstrip('/')
    for candidate in (path, normalized):
        for part in (*reversed(candidate.parents), candidate):
            mode = _mode(part)
            if mode is not None and stat.S_ISLNK(mode):
                raise ValueError(f'Symlink in handoff path: {part}')
    # Keep the checked lexical path. The descriptor walk also refuses links introduced after this check.
    return normalized


def _directory(path):
    path = _path(path)
    mode = _mode(path)
    if mode is None or not stat.S_ISDIR(mode):
        raise ValueError(f'Expected a directory: {path}')
    return path


def _separate(path, inputs):
    if any(path.is_relative_to(other) or other.is_relative_to(path) for other in inputs):
        raise ValueError(f'Output and input directories must be separate: {path}')


def _output(path, inputs):
    path = _path(path)
    if _mode(path) is not None:
        raise ValueError(f'Output already exists: {path}')
    _separate(path, inputs)
    return path


@contextmanager
def _directory_fd(path, *, create=False):
    fd = os.open(path.anchor, DIRECTORY_FLAGS)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_tree(root_fd):
    """Capture each regular file from the directory entry that was inspected."""
    files, directories = {}, set()

    def walk(directory_fd, prefix):
        for name in os.listdir(directory_fd):
            relative = prefix / name
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            is_dir = stat.S_ISDIR(info.st_mode)
            if not (is_dir or stat.S_ISREG(info.st_mode)):
                kind = 'Symlink' if stat.S_ISLNK(info.st_mode) else 'Special file'
                raise ValueError(f'{kind} in handoff tree: {relative}')
            try:
                fd = os.open(name, DIRECTORY_FLAGS if is_dir else FILE_FLAGS, dir_fd=directory_fd)
            except OSError as exc:
                raise ValueError(f'Cannot open inspected handoff path {relative}: {exc}') from exc
            try:
                opened = os.fstat(fd)
                expected_type = stat.S_ISDIR if is_dir else stat.S_ISREG
                if not expected_type(opened.st_mode) or not os.path.samestat(info, opened):
                    raise ValueError(f'Handoff path changed during capture: {relative}')
                if is_dir:
                    directories.add(relative)
                    walk(fd, relative)
                else:
                    with open(fd, 'rb', closefd=False) as stream:
                        files[relative] = stream.read()
            finally:
                os.close(fd)

    walk(root_fd, Path('.'))
    return files, directories


def _tree(path):
    with _directory_fd(path) as fd:
        return _read_tree(fd)


def _require_files(files, required):
    if missing := required - files.keys():
        raise ValueError('Missing required handoff paths: ' + ', '.join(sorted(map(str, missing))))


def _read_object(files, path):
    def unique(pairs):
        fields = {}
        for key, value in pairs:
            if key in fields:
                raise ValueError(f'Duplicate JSON key: {key}')
            fields[key] = value
        return fields

    def invalid_number(value):
        raise ValueError(f'Nonfinite JSON number: {value}')

    def finite_float(value):
        number = float(value)
        if not isfinite(number):
            invalid_number(value)
        return number

    try:
        value = json.loads(files[path].decode('utf-8'), object_pairs_hook=unique,
                           parse_constant=invalid_number, parse_float=finite_float)
        if not isinstance(value, dict):
            raise ValueError('Expected a JSON object')
    except (ValueError, RecursionError) as exc:
        raise ValueError(f'{path.name}: {exc}') from exc
    return value


def _timing_ast(group):
    """Project a fresh tree, keeping the complete payload for pair comparisons."""
    attrs = group.attrs.copy()
    attrs.pop('cell_leakage_power', None)
    if group.name == 'pin' and group.args == ('Y',):
        attrs['function'] = _buffer_function(attrs.get('function'))
    return Group(group.name, group.args, attrs,
                 [_timing_ast(child) for child in group.groups if child.name not in POWER_GROUPS])


def _buffer_function(value):
    """Accept the direct pin reference, including balanced Liberty parentheses."""
    if isinstance(value, str):
        value = ''.join(value.split())
        depth = value.count('(')
        if value == '('*depth + 'A' + ')'*depth:
            return 'A'
    raise ValueError(f'{MASTER}/Y must have a noninverting A-to-Y buffer function')


def _parse_library(text, name):
    """OpenSTA applies units when it reads the cell. The AST loses that order."""
    library = parse(text)
    missing = LIBRARY_UNITS.copy()
    depth = 0
    statement = None
    for match in LEX.finditer(text):
        token = match[0]
        if token.startswith(('/*', '//', '\\')):
            continue
        if token == '{':
            if depth == 1 and statement == 'cell':
                if missing:
                    raise ValueError(f'{name}: declare {", ".join(sorted(missing))} before {MASTER}')
                break
            depth += 1
            statement = None
        elif token == '}':
            depth -= 1
        elif depth == 1:
            if token == ';':
                missing.discard(statement)
                statement = None
            elif statement is None:
                statement = token
    return library


def _walk(group):
    yield group
    for child in group.groups:
        yield from _walk(child)


def _check_signal_ports(cell, name):
    """Only pin, pg_pin and leakage_power may sit in the cell, and no bus or bundle may declare a port."""
    if {child.name for child in cell.groups} - CELL_GROUPS or any(
            group.name in ('bus', 'bundle') for group in _walk(cell)):
        raise ValueError(f'{name}: {MASTER} may contain only pin, pg_pin and leakage_power groups')


def _check_output_load(library, output, name):
    """The external load must equal the effective load, so Y and the library add no capacitance."""
    if any('capacitance' in key and key != 'max_capacitance' for key in output.attrs) or any(
            key.endswith('pin_cap') for key in library.attrs):
        raise ValueError(f'{name}: output pin Y must not carry a capacitance override')


def _check_rails(library, cell, name, voltage):
    """The single supply switches at the corner voltage and the ground rail stays at zero volts."""
    pg_type, rails = {}, {}
    for pg_pin in cell.children('pg_pin'):
        rail = pg_pin.attrs.get('voltage_name')
        if (len(pg_pin.args) != 1 or pg_pin.args[0] in pg_type or pg_pin.groups or rail in rails
                or pg_pin.attrs.keys() != {'pg_type', 'voltage_name'}):
            raise ValueError(f'{name}: invalid pg_pin {pg_pin.args}')
        pg_type[pg_pin.args[0]] = pg_pin.attrs['pg_type']
        rails[rail] = pg_pin.attrs['pg_type']
    if sorted(pg_type.values()) != ['primary_ground', 'primary_power']:
        raise ValueError(f'{name}: expected one primary_power and one primary_ground pg_pin')
    if any('voltage_map' in group.attrs for group in _walk(cell)):
        raise ValueError(f'{name}: voltage_map belongs to the library')
    if 'voltage_map' in library.attrs:
        mapping = library.attrs['voltage_map']
        if not isinstance(mapping, tuple) or len(mapping) != 2:
            raise ValueError(f'{name}: invalid voltage_map {mapping!r}')
        rail = mapping[0]
        try:
            bound = float(mapping[1])
        except ValueError:
            raise ValueError(f'{name}: invalid voltage_map value {mapping[1]!r}') from None
        if rail not in rails or bound != {'primary_power': voltage, 'primary_ground': 0.0}[rails[rail]]:
            raise ValueError(f'{name}: voltage_map {rail} differs from the qualified {voltage} V supply')
    for pin in cell.children('pin'):
        for attr, kind in (('related_power_pin', 'primary_power'), ('related_ground_pin', 'primary_ground')):
            if attr in pin.attrs and pg_type.get(pin.attrs[attr]) != kind:
                raise ValueError(f'{name}: {attr} {pin.attrs[attr]} is not a {kind} pg_pin')


def _leakage_watts(token):
    """Convert nW to binary32 W as OpenSTA does. A positive value must not vanish."""
    from fractions import Fraction

    value = _power_number(token)
    if not value:
        return 0
    return _binary32(_binary32(Fraction(value)) * _binary32(Fraction(1, 10**9)))


def _half(watts):
    """One input state's share at the qualification duty of one half."""
    try:
        return _binary32(watts / 2) if watts else 0
    except ValueError:
        return 0


def _check_cell(library, name, *, timing, voltage):
    cells = library.children('cell')
    if [cell.args for cell in cells] != [(MASTER,)]:
        raise ValueError(f'Expected exactly one {MASTER} cell in clock driver Liberty: {name}')
    cell, = cells
    _check_signal_ports(cell, name)
    pins = cell.children('pin')
    if len(pins) != 2 or {pin.args: pin.attrs.get('direction') for pin in pins} != {
            ('A',): 'input', ('Y',): 'output'}:
        raise ValueError(f'{name}: expected exactly A input and Y output pin directions')
    input_pin = next(pin for pin in pins if pin.args == ('A',))
    if 'function' in input_pin.attrs:
        raise ValueError(f'{name}: input pin A must not have a function')
    output = next(pin for pin in pins if pin.args == ('Y',))
    _buffer_function(output.attrs.get('function'))
    _check_output_load(library, output, name)
    _check_rails(library, cell, name, voltage)

    # OpenSTA resolves table references when reading the cell, even with local indices.
    declared = {(g.name, g.args) for g in library.groups[:library.groups.index(cell)]}
    for kind, template in (('timing', 'lu_table_template'), ('internal_power', 'power_lut_template')):
        for group in output.children(kind):
            for edge in group.groups:
                if (template, edge.args) not in declared:
                    raise ValueError(f'{name}: declare {template} {edge.args} before {MASTER}')

    def check_placement(group):
        if 'cell_leakage_power' in group.attrs:
            if group is not cell or _power_number(group.attrs['cell_leakage_power']) < 0:
                raise ValueError(f'{name}: invalid scalar cell_leakage_power')
            _leakage_watts(group.attrs['cell_leakage_power'])
        for child in group.groups:
            if timing and child.name in ('internal_power', 'power_lut_template'):
                raise ValueError(f'{name}: timing parent contains {child.name}')
            if ((child.name == 'power_lut_template' and group is not library)
                    or (child.name == 'internal_power' and group is not output)
                    or (child.name in ('pin', 'leakage_power') and group is not cell)):
                raise ValueError(f'{name}: misplaced {child.name}')
            check_placement(child)

    leakage = cell.children('leakage_power')
    if (leakage or 'cell_leakage_power' in cell.attrs) and library.attrs.get('leakage_power_unit') != '1nW':
        raise ValueError(f'{name}: leakage_power_unit must be 1nW')
    check_placement(library)
    if not timing and not leakage and 'cell_leakage_power' not in cell.attrs:
        raise ValueError('Missing leakage model')
    if leakage and (len(leakage) != 2 or {leak.attrs.get('when') for leak in leakage} != {'!A', 'A'}):
        raise ValueError(f'{name}: expected leakage_power for !A and A exactly once')
    for leak in leakage:
        if (leak.args or leak.groups or leak.attrs.keys() - {'when', 'value'}
                or _power_number(leak.attrs.get('value')) < 0):
            raise ValueError(f'{name}: invalid leakage_power')
    # The grouped model averages its states at the qualification duty. It must not average to zero.
    watts = [_leakage_watts(leak.attrs['value']) for leak in leakage]
    if any(watts) and not sum(map(_half, watts)):
        raise ValueError(f'{name}: positive leakage_power vanishes in binary32 watts')
    return cell, output


def _check_timing(raw, name, corner, mode):
    text = raw.decode('ascii')
    library = _parse_library(text, name)
    voltage, temperature, tag = CORNERS[corner]
    conditions = library.children('operating_conditions')
    expected = (1, voltage, temperature)
    if (tuple(float(library.attrs[key]) for key in ('nom_process', 'nom_voltage', 'nom_temperature')) != expected
            or library.attrs.get('default_operating_conditions') != corner
            or [group.args for group in conditions] != [(corner,)]
            or tuple(float(conditions[0].attrs[key]) for key in ('process', 'voltage', 'temperature')) != expected):
        raise ValueError(f'Clock driver Liberty operating conditions differ for {corner}: {name}')
    # Native qualification emits this alternate spelling for the same corner and mode.
    native_name = f'zpdk45_std__{tag}__sram_clock__{mode}'
    if library.args not in ((Path(name).stem,), (native_name,)):
        raise ValueError(f'Clock driver Liberty library identity differs: {name}')
    _check_cell(library, name, timing=True, voltage=voltage)
    if validate_rating(text) != RATING_FF:
        raise ValueError(f'Clock driver load rating differs from {RATING_FF} fF: {name}')
    return library


def _power_number(token):
    # Keep these imports local. The installer copies module-level standard
    # library imports into the published rename helper for older kits.
    from decimal import Decimal, InvalidOperation
    from fractions import Fraction
    import re

    if not isinstance(token, str) or not re.fullmatch(
            r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', token.strip()):
        raise ValueError(f'Invalid Liberty power number: {token!r}')
    try:
        value = Decimal(token)
    except InvalidOperation as exc:
        raise ValueError(f'Invalid Liberty power number: {token!r}') from exc
    # Bound exponents before constructing rational numbers from untrusted input.
    if value:
        if not -46 <= value.adjusted() <= 38:
            raise ValueError(f'Power number outside binary32 range: {token}')
        if value.adjusted() in (-46, 38):
            _binary32(Fraction(value.copy_abs()))
    return value


def _binary32_ulp(value):
    """Spacing at a positive magnitude, including the fixed subnormal step."""
    from fractions import Fraction

    exponent = value.numerator.bit_length() - value.denominator.bit_length()
    if value < Fraction(2)**exponent:
        exponent -= 1
    return Fraction(2)**max(exponent - 23, -149)


def _binary32(value):
    """Round a positive Fraction directly to binary32, with ties to even."""
    step = _binary32_ulp(value)
    rounded = round(value / step) * step
    if not 0 < rounded < 2**128:
        raise ValueError('Power number overflows or underflows binary32')
    return rounded


def _power_axis(attr, unit):
    from fractions import Fraction

    if not isinstance(attr, tuple) or len(attr) != 1:
        raise ValueError('Expected one power axis vector')
    points = tuple(_power_number(token) for token in attr[0].split(','))
    if any(point <= 0 for point in points):
        raise ValueError('Expected positive power axis values')
    exact = tuple(map(Fraction, points))
    raw = tuple(map(_binary32, exact))
    scale = Fraction(1, unit)

    def ordered(values, label):
        if any(a >= b for a, b in zip(values, values[1:])):
            raise ValueError(f'Power axis is not strictly increasing in binary32 {label} units')

    ordered(raw, 'raw')
    # Check scaling before and after rounding the source, including the
    # reader's multiplication of two binary32 operands.
    for factor in (scale, _binary32(scale)):
        for values in (exact, raw):
            ordered(tuple(_binary32(point * factor) for point in values), 'SI')
    # Keep both the producer's binary64 ps/fF and the reader's raw binary32
    # coordinate. Equal raw operands with the same unit give equal SI values.
    return tuple((float(point)*1000, native) for point, native in zip(points, raw))


def _check_grid(record, parents):
    from fractions import Fraction

    grid = record['grid']
    if (not isinstance(grid, dict) or grid.keys() != {'slews_ps', 'loads_ff'}
            or any(not isinstance(axis, list) or any(type(v) not in (int, float) for v in axis)
                   for axis in grid.values())):
        raise ValueError('Invalid clock driver power record grid')
    axes = tuple(grid['slews_ps']), tuple(grid['loads_ff'])
    qualified = None
    for name, parent in parents.items():
        template = writer.table_templates(parent)[DELAY_TEMPLATE]
        cell, = parent.children('cell')
        output, = (pin for pin in cell.children('pin') if pin.args == ('Y',))
        arc, = output.children('timing')
        native = tuple(_power_axis(template.attrs[f'index_{i}'], unit) for i, unit in enumerate(AXIS_UNITS, 1))
        if qualified is None:
            qualified = native
        if (writer.table_axes(template) != axes or native != qualified
                or template.attrs.get('variable_1') != 'input_net_transition'
                or template.attrs.get('variable_2') != 'total_output_net_capacitance'):
            raise ValueError(f'Power grid differs from qualified timing axes: {name}')
        for edge in arc.groups:
            _check_edge_axes(edge, qualified)
    # Keep the qualification stimulus inside the interpolation domain. Tcl
    # scales its coordinates without first rounding them to Liberty floats.
    for axis, unit, targets in zip(qualified, AXIS_UNITS, zip(*POWER_LOOKUPS)):
        if len(axis) < 2:
            raise ValueError('Power interpolation requires two points per axis')
        scale = _binary32(Fraction(1, unit))
        low, high = (_binary32(point[1] * scale) for point in (axis[0], axis[-1]))
        if any(not low <= _binary32(Fraction(target, 1000) * scale) <= high for target in targets):
            raise ValueError('Power qualification lookup outside the qualified grid')
    return qualified


def _check_edge_axes(edge, grid):
    for i, unit in enumerate(AXIS_UNITS):
        attr = f'index_{i+1}'
        if attr in edge.attrs and _power_axis(edge.attrs[attr], unit) != grid[i]:
            raise ValueError(f'{edge.name} {attr} differs from the qualified grid')


def _check_power_axes(library, edges, grid):
    variables = ('input_transition_time', 'total_output_net_capacitance')
    templates = {}
    for template in library.children('power_lut_template'):
        key, = template.args
        count = 2 if 'variable_2' in template.attrs else 1
        if (key in templates or template.groups or len(template.attrs) != 2*count
                or any(template.attrs.get(f'variable_{i+1}') != variables[i] for i in range(count))):
            raise ValueError(f'Invalid power_lut_template {key}')
        axes = tuple(_power_axis(template.attrs.get(f'index_{i+1}'), AXIS_UNITS[i]) for i in range(count))
        if axes != grid[:count]:
            raise ValueError(f'Power template {key} axes differ from the qualified grid')
        templates[key] = axes

    for edge in edges:
        key, = edge.args
        if (templates.get(key) != grid or edge.groups
                or edge.attrs.keys() - {'index_1', 'index_2', 'values'}):
            raise ValueError('Invalid internal_power edge template or attributes')
        _check_edge_axes(edge, grid)


def _energy_j(token, scale):
    """Apply the producer's -1 fJ floor in pJ, then OpenSTA's binary32 scaling."""
    from fractions import Fraction

    value = _power_number(token)
    if not value:
        return 0
    exact = Fraction(value)
    if exact < Fraction(-1, 1000):
        raise ValueError(f'invalid internal_power below -1 fJ: {token}')
    magnitude = _binary32(_binary32(abs(exact)) * scale)
    return -magnitude if exact < 0 else magnitude


def _check_energy_margin(energies, columns):
    """Bound independent rise and fall lookups over every load interval."""
    from fractions import Fraction

    rise, fall = energies
    # Half the smallest subnormal rounds to zero on averaging the two edges.
    if min(a + b for a, b in zip(rise, fall)) <= Fraction(1, 2**149):
        raise ValueError('Paired internal_power average is zero or negative at a grid point')
    # OpenSTA looks the edges up at independent input slews and the same load.
    # Bilinear weights are nonnegative and sum to one, so each edge stays above
    # its minimum over the rows of a load column. The sum of the two minima is
    # the lowest paired energy at that column, and a shared load weight keeps
    # the interpolated sum above the lower of the two column sums. Reserve four
    # binary32 steps at the largest magnitude in the interval.
    rows = range(len(rise) // columns)
    sums = [min(rise[r*columns + c] for r in rows) + min(fall[r*columns + c] for r in rows)
            for c in range(columns)]
    for col in range(columns - 1):
        scale = max(max(abs(rise[r*columns + c]), abs(fall[r*columns + c]))
                    for r in rows for c in (col, col + 1))
        floor = min(sums[col], sums[col + 1])
        if floor <= Fraction(1, 2**149) or floor <= 4 * _binary32_ulp(scale):
            raise ValueError(f'Insufficient binary32 internal_power cancellation margin at load interval {col}')


def _check_power_tables(library, output, grid):
    from fractions import Fraction

    groups = output.children('internal_power')
    if (len(groups) != 1 or groups[0].args or groups[0].attrs != {'related_pin': 'A'}
            or sorted(edge.name for edge in groups[0].groups) != ['fall_power', 'rise_power']):
        raise ValueError('Expected A-to-Y internal_power rise and fall tables')
    if library.attrs.get('voltage_unit') != '1V' or library.attrs.get('leakage_power_unit') != '1nW':
        raise ValueError('Unexpected Liberty power units')
    edges = groups[0].groups
    _check_power_axes(library, edges, grid)
    # OpenSTA scales pF x V^2 to joules after rounding the table entry.
    scale = _binary32(Fraction(1, AXIS_UNITS[1]))
    energies = []
    for edge in edges:
        samples = []
        rows = edge.attrs.get('values')
        if not isinstance(rows, tuple) or len(rows) != len(grid[0]):
            raise ValueError('Invalid internal_power row count')
        for row in rows:
            values = row.split(',')
            if len(values) != len(grid[1]):
                raise ValueError('Invalid internal_power column count')
            samples.extend(_energy_j(token, scale) for token in values)
        energies.append(samples)
    _check_energy_margin(energies, len(grid[1]))


def _check_power(tree, qualification_sha, timing, parents):
    files, directories = tree
    required = {POWER_RECORD, *map(Path, timing)}
    _require_files(files, required)
    if directories or files.keys() != required:
        raise ValueError('Unexpected paths in the clock driver power directory')
    record = _read_object(files, POWER_RECORD)
    if (record.keys() != {'schema', 'master', 'qualification_sha256', 'grid', 'files'}
            or type(record['schema']) is not int or record['schema'] != 1 or record['master'] != MASTER):
        raise ValueError('Invalid clock driver power record keys, schema or master')
    if record.get('qualification_sha256') != qualification_sha:
        raise ValueError('Power-view qualification SHA-256 differs')
    entries = record['files']
    if not isinstance(entries, dict) or entries.keys() != timing.keys():
        raise ValueError('Power-view record differs from the required corner and mode inventory')
    grid = _check_grid(record, parents)
    candidates = {}
    for name, timing_sha in timing.items():
        if not isinstance(entries[name], dict) or entries[name].keys() != {'timing_sha256', 'candidate_sha256'}:
            raise ValueError(f'Unexpected power record entry keys: {name}')
        if entries[name]['timing_sha256'] != timing_sha:
            raise ValueError(f'Power-view timing parent SHA-256 differs: {name}')
        raw = files[Path(name)]
        if sha256(raw).hexdigest() != entries[name]['candidate_sha256']:
            raise ValueError(f'Power-view candidate SHA-256 differs: {name}')
        candidates[name] = _parse_library(raw.decode('ascii'), name)
    for corner, names in TIMING_NAMES.items():
        payloads = []
        for name in names.values():
            library = candidates[name]
            payloads.append((library.children('power_lut_template'),
                             [(cell.args, power_payload(cell)) for cell in library.children('cell')]))
        if payloads[0] != payloads[1]:
            raise ValueError(f'Minimum and maximum Liberty power payloads differ at {corner}')
    voltages = {name: CORNERS[corner][0] for corner, names in TIMING_NAMES.items() for name in names.values()}
    for name, library in candidates.items():
        _, output = _check_cell(library, name, timing=False, voltage=voltages[name])
        try:
            _check_power_tables(library, output, grid)
        except ValueError as exc:
            raise ValueError(f'{name}: {exc}') from exc
    for name, library in candidates.items():
        if _timing_ast(library) != _timing_ast(parents[name]):
            raise ValueError(f'Power view changes its qualified timing AST: {name}')


def _write_files(root, files):
    for relative, raw in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)


def _manifest(files, directories, pdk, power):
    _require_files(files, PAYLOAD)
    if {path for path in files if path.is_relative_to('liberty')} != set(TIMING_VIEWS.values()) or any(
            path != Path('liberty') and path.is_relative_to('liberty') for path in directories):
        raise ValueError('Unexpected paths in the qualified timing views')

    try:
        qualification = _read_object(files, QUALIFICATION)
        receipt = _read_object(files, PHYSICAL_RESULT)
        base = {path: sha256(raw).hexdigest() for path, raw in pdk.items()}
        base_liberty = {path.name: sha for path, sha in base.items()
                        if path.parent == LIBERTY_PATH and path.suffix == '.lib'}
        if base_liberty.keys() != BASE_LIBERTY_NAMES or qualification.get('base_liberty_sha256') != base_liberty:
            raise ValueError('Clock driver base Liberty SHA-256 map differs from the installed kit')
        observations = qualification['observations']
        if (len(observations) != len(CORNERS) or any(row['design']['violations'] != [] for row in observations)
                or type(qualification['wire_ff']) not in (int, float)):
            raise ValueError('Clock driver qualification differs from the allocated envelope')
        with TemporaryDirectory(prefix='clkbuf-verify-') as snapshot:
            root = Path(snapshot)
            _write_files(root, {path: files[path] for path in PAYLOAD})
            _write_files(root / 'installed-pdk',
                         {LIBERTY_PATH / name: pdk[LIBERTY_PATH / name] for name in base_liberty})
            physical.qualified_driver(root, base)
        fields = dict(master=MASTER, tapped_drc='pass', lvs='match', junction_geometry='match', truth_table='pass')
        if any(receipt.get(key) != value for key, value in fields.items()):
            raise ValueError('Clock driver physical result must report passing DRC, LVS, junction geometry and logic')
        digests = {path.as_posix(): sha256(files[path]).hexdigest() for path in PAYLOAD}
        netlist_sha = digests[PHYSICAL_VIEWS['cdl'].as_posix()]
        if netlist_sha != sha256(cdl(build_cell(MASTER)).encode('utf-8')).hexdigest():
            raise ValueError('Clock driver CDL differs from the generated netlist')

        timing = {name: digests[path.as_posix()] for name, path in TIMING_VIEWS.items()}
        if qualification.get('candidates') != timing:
            raise ValueError('Qualified timing-view SHA-256 map differs from the Liberty files')
        parents = {name: _check_timing(files[TIMING_VIEWS[name]], name, corner, mode)
                   for corner, names in TIMING_NAMES.items() for mode, name in names.items()}
        qualification_sha = digests[QUALIFICATION.as_posix()]
        if power is not None:
            _check_power(power, qualification_sha, timing, parents)
    except (AttributeError, IndexError, KeyError, OSError, RecursionError, TypeError) as exc:
        raise ValueError(f'Invalid clock-driver handoff: {exc}') from exc

    pdk_sha = sha256(json_text({path.as_posix(): sha for path, sha in base.items()}).encode('utf-8')).hexdigest()
    return dict(schema_version=1, master=MASTER, wire_ff=WIRE_FF, driver_rating_ff=RATING_FF,
                pdk_sha256=pdk_sha, qualification_sha256=qualification_sha,
                physical_result_sha256=digests[PHYSICAL_RESULT.as_posix()], netlist_sha256=netlist_sha,
                timing_views_sha256=timing, files=digests)


def _sealed_manifest(files, directories):
    _require_files(files, INVENTORY)
    if files.keys() != INVENTORY or directories != DIRECTORIES:
        raise ValueError('Unexpected paths in the sealed handoff')
    return _read_object(files, MANIFEST)


def verify_handoff(handoff_dir, pdk, *, power_dir=None):
    """Return the manifest after verifying the exact inventory and its evidence."""
    root, pdk = _directory(handoff_dir), _directory(pdk)
    power = _tree(_directory(power_dir)) if power_dir is not None else None
    files, directories = _tree(root)
    manifest = _sealed_manifest(files, directories)
    expected = _manifest(files, directories, _tree(pdk)[0], power)
    if manifest != expected or files[MANIFEST] != json_text(expected).encode('utf-8'):
        raise ValueError('Handoff manifest differs from the verified inputs or canonical JSON')
    return manifest


def _rename_noreplace(parent_fd, staged_name, out_name):
    from tools._receipt_io import rename_noreplace
    return rename_noreplace(parent_fd, staged_name, out_name)


def export_handoff(source, out, pdk, *, power_dir=None):
    """Verify native qualification output and publish a fresh, sealed handoff."""
    return _export_handoff(source, out, pdk, power_dir)


def _export_handoff(source, out, pdk, power_dir, *, reuse=False):
    source, pdk = _directory(source), _directory(pdk)
    power = _directory(power_dir) if power_dir is not None else None
    inputs = (source, pdk) if power is None else (source, pdk, power)
    out = _output(out, inputs)
    files, directories = _tree(source)
    if reuse:
        _check_reuse(files)
    manifest = _manifest(files, directories, _tree(pdk)[0], _tree(power) if power is not None else None)
    sealed = {path: files[path] for path in PAYLOAD} | {MANIFEST: json_text(manifest).encode('utf-8')}
    with _directory_fd(out.parent, create=True) as parent_fd:
        # Anchor staging and its cleanup to the same parent used by renameat2.
        with TemporaryDirectory(prefix='.clkbuf-handoff-', dir=f'/proc/self/fd/{parent_fd}') as stage:
            temp = Path(stage)
            fd = os.open(temp.name, DIRECTORY_FLAGS, dir_fd=parent_fd)
            try:
                _write_files(Path(f'/proc/self/fd/{fd}'), sealed)
                staged, staged_dirs = _read_tree(fd)
                if _sealed_manifest(staged, staged_dirs) != manifest or staged != sealed:
                    raise ValueError('Staged handoff differs from its verified bytes')
                _rename_noreplace(parent_fd, temp.name, out.name)
            finally:
                os.close(fd)
    return manifest


def _check_reuse(files):
    _require_files(files, BUILD_EVIDENCE | {QUALIFICATION})
    recorded = _read_object(files, QUALIFICATION).get('evidence_sha256')
    expected = {path.as_posix(): sha256(files[path]).hexdigest() for path in BUILD_EVIDENCE}
    if recorded != expected:
        raise ValueError('Reused work evidence SHA-256 map differs from qualification')
    for path in BUILD_EVIDENCE:
        _read_object(files, path)


def build_handoff(pdk, out, *, work=None, reuse_work=None, wire_ff=WIRE_FF):
    """Run the native qualification stages or reuse their bound evidence."""
    pdk = _path(pdk)
    if pdk != ROOT / 'build/pdk':
        raise ValueError('build requires --pdk ROOT/build/pdk because the native stages read that installed kit')
    _directory(pdk)
    if wire_ff != WIRE_FF:
        raise ValueError(f'CLKBUF_X4 qualification requires --wire-ff {WIRE_FF}')
    if work is not None and reuse_work is not None:
        raise ValueError('Select one of --work and --reuse-work')
    out = _output(out, (pdk,))
    if reuse_work is not None:
        work = _directory(reuse_work)
        _output(out, (work,))
    else:
        if work is None:
            work = Path(mkdtemp(prefix='clkbuf-work-', dir=ROOT / 'build'))
        else:
            work = _path(work)
            _separate(work, (pdk, out))
            work.mkdir(parents=True, exist_ok=True)
        if any(work.iterdir()):
            raise ValueError('Build requires an empty --work directory. Use --reuse-work for completed work.')

        from checks.cells.candidates.sram_clock_physical import physical as qualify_physical
        from checks.liberty.sram_clock_electrical import driven_sram
        from checks.liberty.sram_clock_grid import collect
        from checks.liberty.sram_clock_qualification import qualify_clock

        qualify_physical(work / 'physical')
        driven_sram(work / 'electrical', wire_ff)
        collect(work / 'grid', wire_ff)
        qualify_clock(work, wire_ff)
    _export_handoff(work, out, pdk, None, reuse=reuse_work is not None)
    return verify_handoff(out, pdk)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='command', required=True)
    build = subcommands.add_parser('build', help='run native qualification and export a handoff')
    export = subcommands.add_parser('export', help='seal existing qualification output')
    verify = subcommands.add_parser('verify', help='verify a sealed handoff')
    for command in (build, export, verify):
        command.add_argument('--pdk', type=Path, required=True)
    for command in (build, export):
        command.add_argument('--out', type=Path, required=True)
    for command in (export, verify):
        command.add_argument('--power-dir', type=Path)
    scratch = build.add_mutually_exclusive_group()
    scratch.add_argument('--work', type=Path)
    scratch.add_argument('--reuse-work', type=Path)
    build.add_argument('--wire-ff', type=float, default=WIRE_FF)
    export.add_argument('--source', type=Path, required=True)
    verify.add_argument('--handoff-dir', type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == 'build':
            manifest = build_handoff(args.pdk, args.out, work=args.work, reuse_work=args.reuse_work,
                                     wire_ff=args.wire_ff)
        elif args.command == 'export':
            manifest = export_handoff(args.source, args.out, args.pdk, power_dir=args.power_dir)
        else:
            manifest = verify_handoff(args.handoff_dir, args.pdk, power_dir=args.power_dir)
        manifest_sha = sha256(json_text(manifest).encode('utf-8')).hexdigest()
    except (OSError, RuntimeError, ValueError) as exc:
        print(f'clkbuf_handoff: {exc}', file=sys.stderr)
        return 2
    print(f'PASS: {len(manifest["files"]) + 1} files, qualification_sha256={manifest["qualification_sha256"]}, '
          f'{MANIFEST} SHA-256={manifest_sha}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
