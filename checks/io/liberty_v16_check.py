# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Read IO Liberty in OpenSTA and compare its off-grid timing with fresh PEX transients."""
import argparse
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from decimal import Decimal
from itertools import product
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import mkdtemp

from env.python_requirement import require_python
require_python()

from checks.common import job_budget
from checks.contract_core import ContractResult, EvidenceError, SemanticError, load_json_bounded, run_two_stage
from checks.digital.tools.check import clean
from checks.io import v16_liberty_release_contract as release_contract
from checks.io.dual_domain_switching import edge_timing, stage_models
from checks.liberty.interpolation import bracket
from env.lock import load_lock
from generators.digital.liberty.parse import LEX, numbers, parse
from generators.io import liberty_v16 as lib
from generators.io.catalog import BANKS, Bank
from generators.klayout.manifest import executable
from tools.shard_plan import DIGEST, canonical, fields, matches, parse_json, sha256

ABSOLUTE_PS = 50
RELATIVE = 0.05
BASE_STA_REL_TOL = 2e-6
BASE_STA_ABS_TOL = 1e-5
F32_EPS = 2 ** -23  # IEEE 754 binary32 machine epsilon.
DEFAULT_OUT = lib.ROOT/'build/checks/io-liberty-v16'
NATIVE_FAILURES = (OSError, ValueError, AssertionError, subprocess.SubprocessError)
STA_TIMING_TYPES = {'combinational': 'combinational', 'three_state_enable': 'tristate enable',
                    'three_state_disable': 'tristate disable'}
STA_EDGES = {'combinational': ('^', 'v'), 'three_state_enable': ('Z1', 'Z0'),
             'three_state_disable': ('0Z', '1Z')}
RELEASE_REPORT_FIELDS = {'kind', 'run_id', 'tool_lock_sha256', 'plan_sha256', 'kit_sha256', 'data'}
REPORT_BINDING_FIELDS = {'rc_corner', 'characterization_sha256', 'liberty_sha256'}


def _require(condition, message, error=EvidenceError):
    if not condition:
        raise error(message() if callable(message) else message)


@dataclass(frozen=True)
class Readback:
    grid: tuple
    pins: dict
    tables: dict
    cell_names: dict | None = None


def named_groups(group, kind, expected):
    children = group.children(kind)
    _require(not any(len(child.args) != 1 for child in children), lambda: f'{kind}: expected named groups')
    indexed = {child.args[0]: child for child in children}
    _require(len(children) == len(indexed) and indexed.keys() == set(expected), lambda: f'{kind}: inventory differs')
    return indexed


def read_matrix(table, grid):
    _require(table.args == (lib.TIMING_TEMPLATE,), 'unexpected timing table template')
    for axis, key in zip(grid, ('index_1', 'index_2'), strict=True):
        if key in table.attrs and tuple(numbers(table.attrs[key])) != axis:
            raise EvidenceError('timing table indices differ from template')
    rows = table.attrs['values']
    _require(isinstance(rows, tuple), 'timing values require a matrix')
    matrix = tuple(tuple(numbers(row)) for row in rows)
    if len(matrix) != len(grid[0]) or any(len(row) != len(grid[1]) for row in matrix):
        raise EvidenceError('timing table shape differs from slew × load indices')
    _require(not any(value < 0 for row in matrix for value in row), 'timing table contains a negative value')
    return matrix


def numeric_attrs_match(attrs, expected):
    for key, target in expected.items():
        token = attrs.get(key)
        if not isinstance(token, str) or '_' in token:
            return False
        try:
            value = float(token)
        except ValueError:
            return False
        if not math.isfinite(value) or value != target:
            return False
    return True


_ASCII_NUMBER = re.compile(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?')


def split_value_attrs(text, keys):
    """Return numeric attributes whose value is not one plain ASCII numeral (the parser would join or normalize it)."""
    tokens = [m[0] for m in LEX.finditer(text) if not (m[0].startswith(('/*', '//')) or re.fullmatch(r'\\\r?\n', m[0]))]
    bad = set()
    for index, token in enumerate(tokens):
        if token in keys and tokens[index + 1:index + 2] == [':'] and (index == 0 or tokens[index - 1] in (';', '{', '}', '\\')):
            end = next((i for i in range(index, len(tokens)) if tokens[i] == ';'), len(tokens))
            value = tokens[index + 2] if end - index == 3 else ''
            # OpenSTA falls back to defaults for a leading plus inside quotes.
            if value.startswith('"+') or not _ASCII_NUMBER.fullmatch(value[1:-1] if value.startswith('"') else value):
                bad.add(token)
    return bad


_THRESHOLD_STEMS = ('input_threshold', 'output_threshold', 'slew_lower_threshold', 'slew_upper_threshold')
# Pin scope may carry neither spelling of a threshold, nor signal-level overrides (mirrors the bridge).
PIN_OVERRIDES = frozenset(f'{stem}_{suffix}' for stem in _THRESHOLD_STEMS
                          for suffix in ('rise_pct', 'fall_pct', 'pct_rise', 'pct_fall')
                          ) | {'input_signal_level', 'output_signal_level', 'input_voltage', 'output_voltage'}


def read_library(path, cfg, provenance):
    text = path.read_text()
    for key in ('frozen_sha', 'thkox_sha256', 'rc_corner', 'core_corner', 'ngspice_version', 'tool_lock_sha256'):
        if re.findall(rf'^ \* {key}: (.+)$', text, re.M) != [provenance[key]]:
            raise EvidenceError(f'Liberty provenance differs: {key}')
    for cell, digest in lib.layout_hashes(provenance).items():
        if re.findall(rf'^ \* {cell} layout_sha256: (.+)$', text, re.M) != [digest]:
            raise EvidenceError(f'{cell}: Liberty layout provenance differs')

    conditions = dict(process=1, voltage=cfg.v_core, temperature=cfg.temp)
    nominal = {f'nom_{key}': value for key, value in conditions.items()}
    for edge in ('rise', 'fall'):
        nominal.update({f'{key}_pct_{edge}': value for key, value in
                        (('input_threshold', 50), ('output_threshold', 50),
                         ('slew_lower_threshold', 10), ('slew_upper_threshold', 90))})
    split = split_value_attrs(text, {*nominal, *conditions})
    if split & nominal.keys():
        raise EvidenceError('Liberty units, thresholds, or nominal conditions differ')
    if split & conditions.keys():
        raise EvidenceError('Liberty operating conditions differ')

    # Represent repeated complex attributes as named groups for the shared
    # syntax reader, which then applies the same comment and scope rules.
    voltage_map = re.compile(r'^  voltage_map \((\w+), ([^()]+)\);$', re.M)
    try:
        tree = parse(voltage_map.sub(r'  voltage_map (\1) { voltage : \2; }', text))
    except ValueError as exc:
        raise EvidenceError(f'Invalid Liberty syntax: {exc}') from exc
    rails = named_groups(tree, 'voltage_map', lib.PG_PINS)
    if {rail: float(group.attrs['voltage']) for rail, group in rails.items()} != cfg.rails():
        raise EvidenceError('Liberty voltage maps differ from the requested rails')
    expected = dict(delay_model='table_lookup', time_unit='1ps', capacitive_load_unit=('1', 'ff'),
                    voltage_unit='1V', current_unit='1mA', default_operating_conditions='nominal')
    legacy = sorted(f'{key}_{edge}_pct' for key in ('input_threshold', 'output_threshold',
                                                   'slew_lower_threshold', 'slew_upper_threshold')
                    for edge in ('rise', 'fall') if f'{key}_{edge}_pct' in tree.attrs)
    if legacy:
        raise EvidenceError(f'Liberty thresholds use non-standard attribute names: {", ".join(legacy)}')
    if (tree.args != ('zpdk45_io_v16',) or any(tree.attrs.get(key) != value for key, value in expected.items())
            or not numeric_attrs_match(tree.attrs, nominal)):
        raise EvidenceError('Liberty units, thresholds, or nominal conditions differ')
    operating = named_groups(tree, 'operating_conditions', ('nominal',))['nominal']
    if operating.attrs.keys() != conditions.keys() or not numeric_attrs_match(operating.attrs, conditions):
        raise EvidenceError('Liberty operating conditions differ')
    template = named_groups(tree, 'lu_table_template', (lib.TIMING_TEMPLATE,))[lib.TIMING_TEMPLATE]
    if (template.attrs['variable_1'], template.attrs['variable_2']) != (
            'input_net_transition', 'total_output_net_capacitance'):
        raise EvidenceError('timing template axes are not slew × load')
    grid = tuple(tuple(numbers(template.attrs[key])) for key in ('index_1', 'index_2'))
    _require(grid in (lib.SMOKE_GRID, lib.FULL_GRID), 'timing grid is unknown or nonmonotonic')

    pins, tables = {}, {}
    names = {cell: cell for cell in lib.ROLES}
    if {group.args for group in tree.children('cell')} != {(cell,) for cell in names}:
        names = {cell: lib.composite_cell_name(cell, kit_version=(6, 0)) for cell in lib.ROLES}
    cells = named_groups(tree, 'cell', names.values())
    for cell, name in names.items():
        cell_group, role = cells[name], lib.ROLES[cell]
        rails = named_groups(cell_group, 'pg_pin', lib.PG_PINS)
        for rail, group in rails.items():
            if group.attrs != {'pg_type': lib.PG_PINS[rail], 'voltage_name': rail}:
                raise EvidenceError(f'{cell}.{rail}: Liberty rail declaration differs')
        for pin, group in named_groups(cell_group, 'pin', lib.ACTIVE_PINS[role]).items():
            overrides = PIN_OVERRIDES & (group.attrs.keys() | {child.name for child in group.groups})
            if overrides:
                raise EvidenceError(f'{cell}.{pin}: unexpected threshold or signal-level override: '
                                    f'{", ".join(sorted(overrides))}')
            pins[cell, pin] = group.attrs
            direction = lib.ACTIVE_PINS[role][pin]
            three_state = '!OE' if cell == 'IO_BIDIR_IO' and pin == 'PAD' else ''
            if (group.attrs.get('direction') != direction
                    or group.attrs.get('function', '') != lib.FUNCTIONS[role].get(pin, '')
                    or group.attrs.get('three_state', '') != three_state):
                raise EvidenceError(f'{cell}.{pin}: Liberty logic function or pin direction differs')
            if direction in ('input', 'inout'):
                cap, = numbers(group.attrs['capacitance'])
                _require(not cap < 0, lambda: f'{cell}.{pin}: negative input capacitance')
            for timing in group.children('timing'):
                arc = (cell, timing.attrs['related_pin'], pin, timing.attrs['timing_type'],
                       timing.attrs.get('when', ''), timing.attrs['timing_sense'])
                _require(arc not in tables and arc in lib.ARCS,
                         lambda: f'{cell}.{pin}: unexpected or duplicate Liberty arc')
                metrics = {group.name: group for group in timing.groups}
                if len(timing.groups) != len(lib.METRICS) or metrics.keys() != set(lib.METRICS):
                    raise EvidenceError(f'{cell}.{pin}: timing metric inventory differs')
                tables[arc] = {metric: read_matrix(table, grid) for metric, table in metrics.items()}
    _require(tables.keys() == set(lib.ARCS), 'Liberty is missing a required arc')
    return Readback(grid, pins, tables, names)


def audit_domains(readback):
    for (cell, pin), attrs in readback.pins.items():
        io_terminal = pin == 'PAD' or (cell, pin) in {('IO_UP', 'Y'), ('IO_DOWN', 'A')}
        ground, power = BANKS[Bank.IO if io_terminal else Bank.CORE].rails
        for key, expected in (('related_power_pin', power), ('related_ground_pin', ground)):
            if attrs.get(key) != expected:
                raise SemanticError(f'{cell}.{pin}: {key} is {attrs.get(key)}, expected {expected}')


def native_fixtures(work, cell_names=None):
    ports = []
    lines = []
    instances = {}
    for cell, role in lib.ROLES.items():
        instance = f'u_{role}'
        instances[cell] = instance
        connections = []
        for pin, direction in lib.ACTIVE_PINS[role].items():
            port = f'{role}_{pin.lower()}'
            ports.append(port)
            lines.append(f'  {direction} {port};')
            connections.append(f'.{pin}({port})')
        name = cell if cell_names is None else cell_names[cell]
        lines.append(f'  {name} {instance} ({", ".join(connections)});')
    (work/'probe.v').write_text('\n'.join((f'module probe ({", ".join(ports)});', *lines, 'endmodule', '')))
    return instances


def sta_matches(actual, expected):
    # OpenSTA stores table values and uses seconds and farads in single precision.
    return math.isclose(actual, expected, rel_tol=2e-6, abs_tol=1e-5)


def sta_extrapolation_rel_tol(grid, slew):
    _require(math.isfinite(slew), 'OpenSTA extrapolation requires a finite slew')
    xs = grid[0]
    if slew < xs[0]:
        edge_span, distance = xs[1] - xs[0], xs[0] - slew
    elif slew > xs[-1]:
        edge_span, distance = xs[-1] - xs[-2], slew - xs[-1]
    else:
        return BASE_STA_REL_TOL
    _require(edge_span > 0, 'OpenSTA extrapolation requires a positive slew edge span')
    # Linear extrapolation amplifies binary32 rounding by the distance in edge intervals.
    return BASE_STA_REL_TOL + F32_EPS * (distance / edge_span)


def sta_value_matches(actual, expected, grid, slew, *, extra_vertex):
    xs = grid[0]
    if not extra_vertex or xs[0] <= slew <= xs[-1]:
        return sta_matches(actual, expected)
    rel_tol = sta_extrapolation_rel_tol(grid, slew)
    return math.isclose(actual, expected, rel_tol=rel_tol, abs_tol=BASE_STA_ABS_TOL)


def sta_arc_readback(body, arc, readback, point, *, extra_vertex):
    cell, source, target, timing, _, _ = arc
    label = f'{cell} {source} -> {target} {timing} at {point[0]:g} ps, {point[1]:g} fF'
    sections = re.split(rf'^{source} (\S+) -> {target} (\S+)\n', body, flags=re.M)
    edges = {('^' if launch == 'rise' else 'v', edge): out
             for (out, launch, _), edge in zip(lib.edge_specs(arc), STA_EDGES[timing], strict=True)}
    if len(sections) != 7 or set(zip(sections[1::3], sections[2::3])) != edges.keys():
        raise EvidenceError(f'{label}: OpenSTA edge inventory differs')
    timings = {}
    for launch, edge, section in zip(sections[1::3], sections[2::3], sections[3::3], strict=True):
        out = edges[launch, edge]
        slews = re.findall(r'input_net_transition = (\S+)$', section, re.M)
        loads = re.findall(r'total_output_net_capacitance = (\S+)$', section, re.M)
        _require(len(slews) == 2 and len(loads) == 2,
                 lambda: f'{label}: OpenSTA delay and slew coordinates are missing')
        metrics = f'cell_{out}', f'{out}_transition'
        for field, metric, x, y in zip(('Delay', 'Slew'), metrics, slews, loads, strict=True):
            values = re.findall(rf'^{field} = (\S+)$', section, re.M)
            _require(len(values) == 1, lambda: f'{label}: expected one OpenSTA {field} for {out}')
            value, slew, load = map(float, (values[0], x, y))
            if not all(math.isfinite(v) and v >= 0 for v in (value, slew, load)):
                raise EvidenceError(f'{label}: invalid OpenSTA {field} or coordinates')
            expected_slew, expected_load = point
            if not sta_matches(load, expected_load) or (not extra_vertex and not sta_matches(slew, expected_slew)):
                raise EvidenceError(f'{label}: OpenSTA {field} coordinates differ')
            # The extra PAD graph vertex uses its own slew, usually 100 ps.
            if extra_vertex:
                expected_slew = slew
            expected = interpolate(readback.tables[arc][metric], readback.grid,
                                   expected_slew, expected_load, allow_nodes=True)
            if not sta_value_matches(value, expected, readback.grid, expected_slew, extra_vertex=extra_vertex):
                if extra_vertex:
                    raise EvidenceError(f'{label}: OpenSTA {metric} {value!r} ps differs from Liberty {expected!r} ps '
                                        f'at slew {expected_slew!r} ps')
                raise EvidenceError(f'{label}: OpenSTA {metric} {value:g} ps differs from Liberty {expected:g} ps')
            timings[metric] = value
    return timings


def opensta(path, work, readback, probes=()):
    work.mkdir()
    shutil.copyfile(path, work/'candidate.lib')
    names = readback.cell_names or {cell: cell for cell in lib.ROLES}
    instances = native_fixtures(work, names)
    executable_path = executable('sta')
    lock = load_lock(lib.ROOT/'env/tools.lock.json')
    version = next(row['components']['opensta']['version'] for row in lock if row['name'] == 'openroad')
    version_run = subprocess.run([executable_path, '-version'], cwd=work, capture_output=True, text=True, timeout=30)
    if not clean(version_run) or version_run.stdout.strip() != version:
        raise EvidenceError(f'OpenSTA version differs from pinned {version}')
    grid = readback.grid
    script = ['read_liberty candidate.lib', 'read_verilog probe.v', 'link_design probe',
              f'set_input_transition {grid[0][0]} [all_inputs]', f'set_load {grid[1][0]} [all_outputs]',
              'set_max_delay 100000 -from [all_inputs] -to [all_outputs]', 'report_checks']
    script.extend((
        'set saved_bidirect_paths $sta_internal_bidirect_instance_paths_enabled',
        'set sta_internal_bidirect_instance_paths_enabled 1',
        'foreach oe {1 0} {',
        '    puts "SELF_READ $oe"',
        '    set_case_analysis $oe [get_ports bidir_oe]',
        '    report_checks -from [get_ports bidir_a] -to [get_ports bidir_y] -fields {input}',
        '}',
        'puts END_SELF_READ',
        'unset_case_analysis [get_ports bidir_oe]',
        'set sta_internal_bidirect_instance_paths_enabled $saved_bidirect_paths',
    ))
    for cell in lib.ROLES:
        script.extend((f'puts "CELL {cell}"', f'report_lib_cell {names[cell]}', 'puts END_CELL'))
    pairs = tuple(dict.fromkeys((cell, source, target) for cell, source, target, *_ in lib.ARCS))
    points = tuple(dict.fromkeys((*product(*grid), *probes)))
    for index, (slew, load) in enumerate(points):
        # A port load would add the bidirectional pin capacitance to the requested load.
        script.extend((f'set_input_transition {slew} [all_inputs]', f'set_load {load} [all_outputs]',
                       f'set_load -subtract_pin_load {load} [get_nets bidir_pad]'))
        for cell, source, target in pairs:
            inst = instances[cell]
            script.extend((f'puts "ARC {index} {cell} {source} {target}"',
                           f'report_dcalc -from {inst}/{source} -to {inst}/{target} -max -digits 9', 'puts END_ARC'))
    (work/'readback.tcl').write_text('\n'.join((*script, 'exit', '')))
    result = subprocess.run([executable_path, '-exit', 'readback.tcl'], cwd=work,
                            capture_output=True, text=True, timeout=30,
                            env={**os.environ, 'OMP_NUM_THREADS': '1'})
    (work/'opensta.log').write_text(result.stdout + result.stderr)
    _require(clean(result, allow_readline=True), 'OpenSTA readback reported an error or warning, see opensta.log')

    self_read = re.search(r'^SELF_READ 1\n(.*?)^SELF_READ 0\n(.*?)^END_SELF_READ$', result.stdout, re.M | re.S)
    _require(self_read, 'OpenSTA IO_BIDIR_IO self-read reports are missing')
    _require(re.search(r'^Startpoint:', result.stdout[:self_read.start()], re.M),
             'OpenSTA report_checks did not map any paths')
    enabled, disabled = self_read.groups()
    inst, bidir = instances['IO_BIDIR_IO'], names['IO_BIDIR_IO']
    _require(re.search(r'^Startpoint: bidir_a \(input port\)\nEndpoint: bidir_y \(output port\)$', enabled, re.M)
             and re.findall(rf'{inst}/(\w+) \({bidir}\)$', enabled, re.M) == ['A', 'PAD', 'Y'],
             'OpenSTA IO_BIDIR_IO OE=1 did not map the A -> PAD -> Y path')
    _require(disabled.strip() == 'No paths found.', 'OpenSTA IO_BIDIR_IO OE=0 did not report no path')

    cells = re.findall(r'^CELL (\w+)\n(.*?)^END_CELL$', result.stdout, re.M | re.S)
    if len(cells) != len(lib.ROLES) or {name for name, _ in cells} != lib.ROLES.keys():
        raise EvidenceError('OpenSTA cell inventory differs')
    for cell, body in cells:
        observed = re.findall(r'^ (\w+) (input|output|bidirect|power|ground)\b', body, re.M)
        observed = [(pin, 'inout' if kind == 'bidirect' else kind) for pin, kind in observed]
        expected = lib.ACTIVE_PINS[lib.ROLES[cell]] | {pin: kind[8:] for pin, kind in lib.PG_PINS.items()}
        if len(observed) != len(expected) or dict(observed) != expected:
            raise EvidenceError(f'{cell}: OpenSTA pin inventory differs')
        mapped = re.findall(r'^ (\w+) -> (\w+)\n  (.+)\n(?:  when (.+)\n)?', body, re.M)
        expected_arcs = {(source, target, STA_TIMING_TYPES[timing], condition)
                         for owner, source, target, timing, condition, _ in lib.ARCS if owner == cell}
        if len(mapped) != len(expected_arcs) or set(mapped) != expected_arcs:
            raise EvidenceError(f'{cell}: OpenSTA library timing arcs differ')

    reports = re.findall(r'^ARC (\d+) (\w+) (\w+) (\w+)\n(.*?)^END_ARC$', result.stdout, re.M | re.S)
    expected_reports = {(str(index), *pair) for index in range(len(points)) for pair in pairs}
    if len(reports) != len(expected_reports) or {tuple(report[:4]) for report in reports} != expected_reports:
        raise EvidenceError('OpenSTA arc report inventory differs')
    timings = {}
    for index, cell, source, target, body in reports:
        pair = cell, source, target
        point = points[int(index)]
        sections = re.split(r'^Arc type: (.+)\n', body, flags=re.M)
        arcs = {STA_TIMING_TYPES[arc[3]]: arc for arc in lib.ARCS if arc[:3] == pair}
        duplicate = pair == ('IO_BIDIR_IO', 'PAD', 'Y')
        kinds = list(arcs) * (2 if duplicate else 1)
        if sorted(sections[1::2]) != sorted(kinds):
            raise EvidenceError(f'{cell} {source} -> {target}: missing or unexpected OpenSTA arc type')
        for kind, section in zip(sections[1::2], sections[2::2], strict=True):
            arc = arcs[kind]
            key = (arc, *point)
            # The receiver's input graph vertex is reported first.
            extra_vertex = duplicate and key in timings
            measured = sta_arc_readback(section, arc, readback, point, extra_vertex=extra_vertex)
            if not extra_vertex:
                timings[key] = measured
    return dict(version=version, cells=len(cells), arcs=len(lib.ARCS), errors=0, warnings=0), timings


def interior_points(grid):
    midpoints = (tuple(math.sqrt(axis[index] * axis[index + 1]) for axis in grid) for index in (0, -2))
    # Each table node has 0.95 ** 2 interpolation weight at one of these probes.
    near_nodes = []
    for axis in grid:
        probes = [left + 0.05 * (right - left) for left, right in zip(axis, axis[1:])]
        probes.append(axis[-1] - 0.05 * (axis[-1] - axis[-2]))
        near_nodes.append(probes)
    return tuple(dict.fromkeys((*midpoints, *product(*near_nodes))))


def interpolate(matrix, grid, x, y, *, allow_nodes=False):
    xs, ys = grid
    if allow_nodes:
        # Select the adjacent interval at a table node, including either endpoint.
        upper_x = max(1, min(len(xs) - 1, bisect_left(xs, x)))
        upper_y = max(1, min(len(ys) - 1, bisect_left(ys, y)))
        x0, x1 = xs[upper_x - 1], xs[upper_x]
        y0, y1 = ys[upper_y - 1], ys[upper_y]
    else:
        x0, x1 = bracket(xs, x)
        y0, y1 = bracket(ys, y)
    i, j = xs.index(x0), ys.index(y0)
    a, b = (x - x0)/(x1 - x0), (y - y0)/(y1 - y0)
    return (1-a)*((1-b)*matrix[i][j] + b*matrix[i][j+1]) + a*((1-b)*matrix[i+1][j] + b*matrix[i+1][j+1])


def replay(context, work, grid, arcs=lib.ARCS):
    work.mkdir()

    def run(job):
        (point, (slew, load)), (index, arc) = job
        cases = {}
        timings = {}
        for edge, launch_edge, bias in lib.edge_specs(arc):
            if bias not in cases:
                cases[bias] = lib.simulate(context, work/f'{point}-{index}-{bias}', arc, slew, load, bias)
            axis, traces, ends, source_v, output_v, (voltage, device, pair) = cases[bias]
            if not 0 <= voltage <= lib.THIN_MAX_V:
                raise SemanticError(f'{arc[0]} {arc[1]} -> {arc[2]}: off-grid thin-oxide {device} |{pair}| '
                                    f'peak {voltage:.9g} V outside 0–{lib.THIN_MAX_V:g} V '
                                    f'at {slew:.6g} ps slew and {load:.6g} fF load (bias={bias})')
            rising = launch_edge == 'rise'
            interval = ends[:2] if rising else ends[1:]
            violations = []
            measured = edge_timing(violations, 'off-grid replay', axis, *traces[:2], source_v, output_v, interval,
                                   rising=rising, output_rising=edge == 'rise', delay_band=(0, math.inf))
            _require(not violations, lambda: f'{arc}: {violations[0]["diagnostic"]}')
            timings[f'cell_{edge}'] = 1000 * measured['delay_ns']
            timings[f'{edge}_transition'] = 1000 * measured['edge_ns']
        return (arc, slew, load), timings

    jobs = product(enumerate(interior_points(grid)), enumerate(arcs))
    with ThreadPoolExecutor(max_workers=job_budget()) as pool:
        return dict(pool.map(run, jobs))


def compare(readback, observations, *, sta_timings=None):
    rows = []
    for (arc, slew, load), timings in observations.items():
        for metric, actual in timings.items():
            estimated = (interpolate(readback.tables[arc][metric], readback.grid, slew, load)
                         if sta_timings is None else sta_timings[arc, slew, load][metric])
            error = abs(estimated - actual)
            tolerance = max(ABSOLUTE_PS, RELATIVE * actual)
            percent = 100 * error / actual if actual else None
            rows.append(dict(arc=arc, metric=metric, slew_ps=slew, load_ff=load, simulated_ps=actual,
                             interpolated_ps=estimated, error_ps=error, error_pct=percent,
                             tolerance_ps=tolerance, passed=error <= tolerance))
    return rows


def require_agreement(rows):
    for row in rows:
        if not row['passed']:
            raise SemanticError(f'{row["arc"][0]} {row["metric"]}: off-grid error '
                                f'{row["error_ps"]:.6g} ps exceeds {row["tolerance_ps"]:.6g} ps '
                                f'at {row["slew_ps"]:.6g} ps slew and {row["load_ff"]:.6g} fF load')


def mutate_once(text, old, new):
    _require(text.count(old) == 1, 'expected exactly one fault injection site', ValueError)
    return text.replace(old, new, 1)


def swapped_rail(text):
    start = text.index('  cell (IO_UP) {')
    end = text.index('    pin (Y) {', start)
    changed = mutate_once(text[start:end], 'related_power_pin : VDDC;', 'related_power_pin : VDDIO;')
    return text[:start] + changed + text[end:]


def corrupt_delay(text, index):
    start = text.index('        cell_rise (', text.index('  cell (IO_UP) {'))
    table = re.search(r'values \(([^)]*)\);', text[start:])
    _require(table is not None, 'missing IO_UP delay fault injection site', ValueError)
    values = list(re.finditer(r'[0-9.eE+-]+', table[1]))
    value = values[index]
    offset = start + table.start(1)
    return text[:offset+value.start()] + f'{float(value[0]) + 500:.12g}' + text[offset+value.end():]


def refusal_controls(work):
    # Any attempted ngspice launch, including a version query, leaves a marker.
    _, models, _ = stage_models(lib.routed.KIT, work)
    model = models/lib.THKOX_MODEL
    content = model.read_bytes()
    model.write_bytes(bytes((content[0] ^ 1,)) + content[1:])
    dummy = work/'prefix/bin'
    dummy.mkdir(parents=True)
    marker = work/'ngspice-launched'
    tool = dummy/'ngspice'
    tool.write_text('#!/bin/sh\n: > "$IO_LIBERTY_CONTROL_MARKER"\nexit 99\n')
    tool.chmod(0o700)
    env = {**os.environ, 'TOOLS_PREFIX': str(dummy.parent), 'IO_LIBERTY_CONTROL_MARKER': str(marker)}
    rows = []
    controls = (
        ('wrong_model_digest', ('--thkox-model', str(model)), 'SHA-256 differs'),
        ('forbidden_temperature', ('--temp', '85'), 'requires 25 °C'),
        ('supply_outside_envelope', ('--v-io', '1.98'), 'supply outside'),
    )
    for name, args, expected in controls:
        marker.unlink(missing_ok=True)
        output = work/name
        proc = subprocess.run([sys.executable, '-m', 'generators.io.liberty_v16', '--out', str(output), *args],
                              cwd=lib.ROOT, env=env, text=True, capture_output=True, timeout=30)
        invoked = marker.exists()
        caught = (proc.returncode == 2 and expected in proc.stderr and not invoked
                  and not (output/'zpdk45_io_v16.lib').exists())
        rows.append(dict(name=name, status=proc.returncode, ngspice_invoked=invoked,
                         diagnostic=proc.stderr.strip(), caught=caught))
    return rows


def mutated_controls(path, work, context, readback, observations):
    text = path.read_text()
    swapped = work/'swapped-rail.lib'
    swapped.write_text(swapped_rail(text))
    swapped_readback = read_library(swapped, context.conditions, context.provenance)
    native, _ = opensta(swapped, work/'sta-swapped-rail', swapped_readback)
    swapped_result = run_two_stage((), (lambda: audit_domains(swapped_readback),))

    # Table edits leave the independently simulated DUT, stimulus, and load unchanged.
    io_up = {point: timings for point, timings in observations.items() if point[0][0] == 'IO_UP'}
    controls = [dict(name='swapped_domain_rail', status=swapped_result.status, opensta=native,
                     diagnostic=' '.join(swapped_result.diagnostics), caught=swapped_result.status == 1)]
    slews, loads = readback.grid
    last = (len(slews) - 1, len(loads) - 1)
    corner_names = {(0, 0): 'corrupted_nldm_value', last: 'corrupted_upper_nldm_value'}
    for index, (i, j) in enumerate(product(range(len(slews)), range(len(loads)))):
        name = corner_names.get((i, j), f'corrupted_nldm_value_{i}_{j}')
        corrupt = work/f'{name}.lib'
        corrupt.write_text(corrupt_delay(text, index))
        corrupt_readback = read_library(corrupt, context.conditions, context.provenance)
        rows = compare(corrupt_readback, io_up)
        result = run_two_stage((), (lambda: require_agreement(rows),))
        controls.append(dict(name=name, table_node=(i, j), status=result.status, rows=rows,
                             diagnostic=' '.join(result.diagnostics), caught=result.status == 1))
    return controls


def validate_deck_digests(record, decks, cells):
    if not isinstance(decks, dict) or decks.keys() != cells:
        raise EvidenceError('characterization provenance.decks must map the native cell inventory')
    merged = 'shard_pex_sha256' in record
    for cell, hashes in decks.items():
        label = f'characterization provenance.decks.{cell}'
        if merged:
            fields(hashes, {'layout_sha256'}, label)
        else:
            fields(hashes, {'layout_sha256', 'pex_sha256'}, label)
        for key, digest in hashes.items():
            matches(digest, DIGEST, f'{label}.{key}')
    if merged:
        shards = record['shard_pex_sha256']
        if not isinstance(shards, list) or len(shards) < 2:
            raise EvidenceError('characterization shard_pex_sha256 requires at least two shard inventories')
        for index, shard in enumerate(shards):
            label = f'characterization shard_pex_sha256[{index}]'
            fields(shard, cells, label)
            for cell, digest in shard.items():
                matches(digest, DIGEST, f'{label}.{cell}')


def validate_characterization_points(rows, grid):
    missing = set(lib.points(grid))
    _require(isinstance(rows, (list, tuple)) and len(rows) == len(missing), 'incomplete characterization grid')
    for index, row in enumerate(rows):
        label = f'characterization points[{index}]'
        _require(isinstance(row, (list, tuple)) and len(row) == 4, lambda: f'{label}: expected four fields')
        point = tuple(row[:3])
        if any(type(value) is not int for value in point) or point not in missing:
            raise EvidenceError(f'{label}: invalid or duplicate arc or grid coordinate')
        missing.remove(point)
        _require(isinstance(row[3], dict), lambda: f'{label}: expected a metrics object')
        lib.validate_metrics(row[3])


def characterization_binding(raw, snapshot, cfg, provenance, grid):
    """Bind the submitted characterization to the native inputs and Liberty readback."""
    record = parse_json(raw)
    reported = record['provenance']
    validate_deck_digests(record, reported['decks'], provenance['decks'].keys())
    if (reported['rc_corner'] != cfg.rc_corner or lib.layout_hashes(reported) != lib.layout_hashes(provenance)
            or {key: value for key, value in reported.items() if key != 'decks'}
            != {key: value for key, value in provenance.items() if key != 'decks'}):
        raise EvidenceError('characterization provenance differs from native extraction')
    rails = record['rails_v']
    temperature = record['temperature_c']
    if (rails != cfg.rails() or any(type(value) not in (int, float) for value in rails.values())
            or type(temperature) not in (int, float) or temperature != cfg.temp
            or record['grid'] != [list(axis) for axis in grid]
            or any(type(value) is not int for axis in record['grid'] for value in axis)
            or record['arcs'] != [list(arc) for arc in lib.ARCS]):
        raise EvidenceError('characterization differs from the checked conditions, grid or arcs')
    digest = sha256(snapshot)
    _require(record['liberty_sha256'] == digest, 'characterization Liberty digest differs from the checked Liberty')
    validate_characterization_points(record['points'], grid)
    if lib.emit(cfg, grid, reported, record['points']).encode() != snapshot:
        raise EvidenceError('characterization differs from the checked Liberty')
    return record, dict(rc_corner=cfg.rc_corner, characterization_sha256=sha256(raw), liberty_sha256=digest)


def validate_sta_support(support, binding, record):
    label = 'supplemental STA report'
    fields(support, RELEASE_REPORT_FIELDS | REPORT_BINDING_FIELDS, label)
    for field, expected in binding.items():
        _require(support[field] == expected, lambda: f'{label}: {field} differs from checked corner')
    fields(support['data'], {'outside', 'bidir'}, label)
    if support['kind'] != 'sta' or support['tool_lock_sha256'] != record['provenance']['tool_lock_sha256']:
        raise EvidenceError(f'{label}: kind or tool lock differs')
    release_contract._name(support['run_id'], label)
    for key in ('plan_sha256', 'kit_sha256'):
        release_contract._digest(support[key], label)
    try:
        payload = report_json(dict(grid=[], held_out=[], **support['data']))
        observed = release_contract._sta(release_contract._decode(payload, label), label)
    except release_contract._Invalid as error:
        raise EvidenceError(str(error)) from error
    corner = record['provenance']['core_corner']
    outside_points = release_contract._outside(*record['grid'])
    outside = {(corner, *arc[:4], metric, *point)
               for arc in lib.ARCS for metric in lib.METRICS for point in outside_points}
    _require(observed['outside'].keys() == outside, f'{label}: outside coverage differs from the checked grid')
    vectors = release_contract._expected_vectors('bidir')
    bidir = {cell: vectors for cell, role in lib.ROLES.items() if role == 'bidir'}
    _require(observed['bidir'] == {corner: bidir}, f'{label}: BIDIR vectors differ from the checked corner')


def report_json(value):
    """Encode supplemental decimals as JSON numbers without float rounding."""
    if isinstance(value, Decimal):
        return str(value).encode('ascii')
    if isinstance(value, list):
        return b'[' + b','.join(map(report_json, value)) + b']'
    if isinstance(value, dict):
        return b'{' + b','.join(canonical(key) + b':' + report_json(item) for key, item in sorted(value.items())) + b'}'
    return canonical(value)


def release_reports(record, timings, rows, support):
    """Translate checked timings and supplemental STA evidence to release reports."""
    extracted = dict(grid=[], held_out=[])
    sta = dict(grid=[], held_out=[], **support['data'])
    core = record['provenance']['core_corner']
    for index, x, y, metrics in record['points']:
        arc = lib.ARCS[index]
        for metric in lib.METRICS:
            point = [core, *arc[:4], metric, x, y]
            extracted['grid'].append([*point, metrics[metric]])
            sta['grid'].append([*point, timings[arc, x, y][metric]])
    for row in rows:
        point = [core, *row['arc'][:4], row['metric'], row['slew_ps'], row['load_ff']]
        extracted['held_out'].append([*point, row['simulated_ps']])
        sta['held_out'].append([*point, row['interpolated_ps']])
    envelope = {key: support[key] for key in RELEASE_REPORT_FIELDS if key in support}
    reports = {}
    for kind, data in (('extracted', extracted), ('sta', sta)):
        report = envelope | dict(kind=kind, data=data)
        payload = report_json(report) + b'\n'
        decoded = release_contract._decode(payload, kind)
        release_contract._fields(decoded, kind, RELEASE_REPORT_FIELDS)
        release_contract._REPORT_READERS[kind](decoded['data'], kind)
        reports[kind] = payload
    return reports


def verify(path, cfg, work, *, controls=False, characterization=None, sta_support=None):
    details = {}
    snapshot = work/'submitted.lib'

    def validate():
        nonlocal context, readback, record, support, timings
        _require(not (sta_support is not None and characterization is None), 'release reports require characterization')
        try:
            context = lib.prepare(cfg, work)
            shutil.copyfile(path, snapshot)
            readback = read_library(snapshot, cfg, context.provenance)
            details.update(liberty_sha256=lib.digest(snapshot), provenance=context.provenance,
                           grid=readback.grid, tolerance=dict(absolute_ps=ABSOLUTE_PS, relative=RELATIVE))
            if characterization is not None:
                record, binding = characterization_binding(characterization.read_bytes(), snapshot.read_bytes(),
                                                           cfg, context.provenance, readback.grid)
                details.update(binding)
                if sta_support is not None:
                    support = load_json_bounded(sta_support.read_bytes(), max_bytes=release_contract._MAX_JSON_BYTES,
                                                max_depth=release_contract._MAX_DEPTH)
                    validate_sta_support(support, binding, record)
            details['opensta'], timings = opensta(snapshot, work/'sta', readback, interior_points(readback.grid))
        except NATIVE_FAILURES as error:
            raise EvidenceError(str(error)) from error

    def check():
        audit_domains(readback)
        try:
            observations = replay(context, work/'replay', readback.grid)
            rows = compare(readback, observations, sta_timings=timings)
            percents = [row['error_pct'] for row in rows if row['error_pct'] is not None]
            details.update(off_grid=rows, max_error_ps=max(row['error_ps'] for row in rows),
                           max_error_pct=max(percents, default=0))
            require_agreement(rows)
            if controls:
                preflight = refusal_controls(work/'preflight')
                details['controls'] = preflight + mutated_controls(snapshot, work, context, readback, observations)
        except NATIVE_FAILURES as error:
            raise EvidenceError(str(error)) from error
        if controls and not all(row['caught'] for row in details['controls']):
            raise SemanticError('a planted negative control escaped detection')

    context = readback = record = support = timings = None
    result = run_two_stage((validate,), (check,))
    if result.status == 0 and support is not None:
        try:
            reports = release_reports(record, timings, details['off_grid'], support)
            for kind, payload in reports.items():
                lib.publish(work/f'{kind}-report.json', payload)
            details['release_reports'] = {kind: f'{kind}-report.json' for kind in reports}
            details.update({f'{kind}_report_sha256': sha256(payload) for kind, payload in reports.items()})
        except (*NATIVE_FAILURES, EvidenceError, TypeError, KeyError) as error:
            result = ContractResult(2, 'invalid_evidence', (str(error),), {})
    result.details.update(details)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    lib.add_conditions(parser)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--smoke', action='store_true',
                           help='characterize and verify the compact grid with controls')
    selection.add_argument('--liberty', type=Path, help='verify a previously characterized compact or full grid')
    parser.add_argument('--characterization', type=Path, help='bind verification to these exact characterization bytes')
    parser.add_argument('--sta-support', type=Path,
                        help='write release reports using outside and bidir STA evidence bound to the same inputs')
    parser.add_argument('--out', type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    out = args.out.resolve()
    try:
        out.mkdir(parents=True, exist_ok=True)
        work = Path(mkdtemp(prefix='verify-', dir=out))
        cfg = lib.conditions_from_args(args)
        path = lib.characterize(cfg, out) if args.smoke else args.liberty
        characterization = args.characterization or (out/'characterization.json' if args.smoke else None)
        result = verify(path, cfg, work, controls=args.smoke, characterization=characterization,
                        sta_support=args.sta_support)
        if 'release_reports' in result.details:
            result.details['release_reports'] = {
                kind: str(Path(work.name) / name) for kind, name in result.details['release_reports'].items()
            }
    except NATIVE_FAILURES as error:
        result = ContractResult(2, 'invalid_evidence', (str(error),), {})
    try:
        lib.publish(out/'verification.json', canonical(asdict(result)) + b'\n')
    except (OSError, ValueError) as error:
        print(f'IO Liberty verification receipt failed: {error}', file=sys.stderr)
        return 2
    if result.status:
        for diagnostic in result.diagnostics:
            print(diagnostic, file=sys.stderr)
    details = result.details
    if 'liberty_sha256' in details:
        print(f'IO Liberty SHA-256 {details["liberty_sha256"]}')
    if 'opensta' in details:
        sta = details['opensta']
        print(f'OpenSTA {sta["version"]}: {sta["cells"]} cells, {sta["arcs"]} arcs, '
              f'{sta["errors"]} errors, {sta["warnings"]} warnings')
    if 'off_grid' in details:
        print(f'ngspice off-grid: {len(details["off_grid"])} comparisons, '
              f'max {details["max_error_ps"]:.6g} ps, max {details["max_error_pct"]:.6g}%')
    if 'release_reports' in details:
        print(f'IO Liberty release reports: {work}')
    for row in details.get('controls', ()):
        state = 'caught' if row['caught'] else 'missed'
        print(f'{row["name"]}: {state} (status {row["status"]})')
    print(f'IO Liberty verification: status {result.status}')
    return result.status


if __name__ == '__main__':
    raise SystemExit(main())
