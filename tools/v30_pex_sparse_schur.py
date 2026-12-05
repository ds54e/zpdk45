#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Floating-fill finite-volume electrostatics and a distributed 100 um wire coupon."""

import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
require_python()

import argparse
from dataclasses import dataclass, replace
import grp
import hashlib
from itertools import combinations
import math
import os
import pwd
import struct
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace
from unittest.mock import patch

# Set the native thread limits before importing the numerical libraries in the CLI.
PIN_ENV = dict.fromkeys(('OMP_THREAD_LIMIT', 'OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS'), '1')
if __name__ == '__main__':
    os.environ.update(PIN_ENV)

import numpy as np
from scipy import sparse
from scipy.sparse import linalg

from generators.fill import FillEngine
from generators.pex import complete_mesh, corners, field_solver, rules
from generators.pex.coefficients import Environment
from generators.pex.field_solver import EPSILON_0_F_PER_M, Rectangle
from tools import v22_sram_tile_invariance as receipt_io
from tools.shard_plan import parse_json

ROOT = rules.ROOT
LAYERS = tuple(f'metal{i}' for i in range(1, 5))
CORNERS = ('low', 'typ', 'high')
WIRES = ('aggressor', 'signal', 'victim')
SUBSTRATE = 'substrate'
LENGTH_NM = 100_000
TOLERANCE = 1e-12
OFF_DIAGONAL_LIMIT = 1e-15
REFINEMENT_LIMIT = 0.02
RESOLUTION = 16
CORNER_FILE = Path('tech') / corners.FILENAME
INPUTS = (Path('tech/stack.json'), Path('tech/rules.json'), CORNER_FILE)
RECEIPT = 'receipt.json'
SPICE = 'postfill_100um.spice'
RUNTIME = 'runtime.json'
FILE_LIMIT = 16 * 1024 * 1024


class Regression(ArithmeticError):
    """A numerical, physical or control gate failed."""


@dataclass(frozen=True)
class FloatingSolution:
    terminals: tuple[str, ...]
    matrix_F_per_m: np.ndarray
    floating_terminals: tuple[str, ...]
    floating_potentials_V: np.ndarray
    floating_charges_F_per_m: np.ndarray
    mesh_cells: int
    dielectric_cells: int
    gauss_residual: float
    floating_residual: float

    @property
    def unknowns(self):
        return self.dielectric_cells + len(self.floating_terminals)


def _require(condition, message):
    if not condition:
        raise Regression(message)


def _axis(values):
    axis = np.asarray(values, dtype=float)
    if (axis.ndim != 1 or len(axis) < 2 or not np.all(np.isfinite(axis))
            or not np.all(np.isfinite(np.diff(axis))) or np.any(np.diff(axis) <= 0)):
        raise ValueError('mesh faces must be finite and strictly increasing')
    return axis


def _mesh_labels(x, y, rectangles, boundaries, names):
    indices = {name: index for index, name in enumerate(names)}
    labels = np.full((len(y) - 1, len(x) - 1), -1, dtype=int)
    faces_x, faces_y = (dict(zip(axis, range(len(axis)), strict=True)) for axis in (x, y))
    for rect in rectangles:
        try:
            left, right = faces_x[rect.left], faces_x[rect.right]
            bottom, top = faces_y[rect.bottom], faces_y[rect.top]
        except KeyError as error:
            raise ValueError('rectangle must align with finite mesh faces') from error
        if left >= right or bottom >= top:
            raise ValueError('rectangle must have positive area')
        cells = labels[bottom:top, left:right]
        index = indices[rect.terminal]
        if np.any((cells >= 0) & (cells != index)):
            raise ValueError('overlapping distinct conductors')
        cells[:] = index

    # Extend the labels by one cell to detect contacts with a named wall,
    # including corner-only conductor contacts. Unnamed walls are insulating.
    padded = np.pad(labels, 1, constant_values=-1)
    sides = {'left': padded[1:-1, 0], 'right': padded[1:-1, -1],
             'bottom': padded[0, 1:-1], 'top': padded[-1, 1:-1]}
    for side, name in boundaries.items():
        sides[side][:] = indices[name]
    for first, second in (
        (padded[:, :-1], padded[:, 1:]), (padded[:-1, :], padded[1:, :]),
        (padded[:-1, :-1], padded[1:, 1:]), (padded[:-1, 1:], padded[1:, :-1]),
    ):
        if np.any((first >= 0) & (second >= 0) & (first != second)):
            raise ValueError('distinct terminals touch at a face or corner')
    return labels


def _band_permittivities(y, dielectrics):
    faces = dict(zip(y, range(len(y)), strict=True))
    eps = np.empty(len(y) - 1)
    previous = y[0]
    for low, high, epsilon in dielectrics:
        if low != previous or high not in faces or high <= low or not math.isfinite(epsilon) or epsilon <= 0:
            raise ValueError('invalid, unaligned or noncontiguous dielectric bands')
        eps[faces[low]:faces[high]] = epsilon
        previous = high
    if previous != y[-1]:
        raise ValueError('dielectric bands must cover domain')
    return eps[:, None]


def _faces(ids, dielectric, eps, dx, dy, boundaries, terminals):
    # Half-cell resistances are in series across dielectric interfaces.
    # Inside a metal rectangle all cells share an ID and have zero resistance.
    rx = np.where(dielectric, dx[None, :] / (2 * eps), 0)
    ry = np.where(dielectric, dy[:, None] / (2 * eps), 0)
    edges = []

    def add(a, b, distance, length):
        a, b, distance, length = np.broadcast_arrays(a, b, distance, length)
        separate = a != b
        distance = distance[separate]
        if np.any(distance <= 0):
            raise ValueError('invalid distance between distinct cells or terminals')
        conductance = length[separate] / distance
        if not np.all(np.isfinite(conductance)) or np.any(conductance <= 0):
            raise ValueError('nonfinite or zero face conductance')
        edges.append((a[separate], b[separate], conductance))

    add(ids[:, :-1], ids[:, 1:], rx[:, :-1] + rx[:, 1:], dy[:, None])
    add(ids[:-1, :], ids[1:, :], ry[:-1, :] + ry[1:, :], dx[None, :])
    for side, cells, distance, length in (
        ('left', ids[:, 0], rx[:, 0], dy), ('right', ids[:, -1], rx[:, -1], dy),
        ('bottom', ids[0, :], ry[0, :], dx), ('top', ids[-1, :], ry[-1, :], dx),
    ):
        if side in boundaries:
            add(cells, terminals.index(boundaries[side]), distance, length)
    return (np.concatenate(part) for part in zip(*edges, strict=True))


def solve_floating_fill(x, y, signal, floating, dielectrics, boundaries=None):
    """Return the retained Maxwell matrix (F/m) with substrate ordered last.

    Signal and floating are sequences of Rectangle objects. Each distinct
    floating name denotes one equipotential tile. The potential and charge
    arrays have one row per floating name and one column per retained
    terminal excitation. Coordinates use any consistent length unit.
    """
    x, y = _axis(x), _axis(y)
    signal, floating = tuple(signal), tuple(floating)
    boundaries = {'bottom': SUBSTRATE} if boundaries is None else dict(boundaries)
    if boundaries.get('bottom') != SUBSTRATE or boundaries.keys() - {'left', 'right', 'top', 'bottom'}:
        raise ValueError('a substrate bottom boundary and known boundary sides are required')
    fixed_names = [r.terminal for r in signal] + list(boundaries.values())
    fill_names = [r.terminal for r in floating]
    if any(not isinstance(name, str) or not name for name in fixed_names + fill_names):
        raise ValueError('terminal names must be nonempty strings')
    if set(fill_names) & set(fixed_names) or len(set(fill_names)) != len(fill_names):
        raise ValueError('each floating tile must have its own distinct name')
    terminals = (*sorted(set(fixed_names) - {SUBSTRATE}), SUBSTRATE)
    if len(terminals) < 2:
        raise ValueError('at least two signal/reference terminals are required')
    floating_terminals = tuple(sorted(fill_names))
    names = terminals + floating_terminals
    ns, nm = len(terminals), len(names)
    ids = _mesh_labels(x, y, signal + floating, boundaries, names)
    eps = _band_permittivities(y, dielectrics)
    dielectric = ids < 0
    nd = int(np.count_nonzero(dielectric))
    size = nm + nd
    ids[dielectric] = np.arange(nm, size)
    a, b, g = _faces(ids, dielectric, eps, np.diff(x), np.diff(y), boundaries, names)
    laplacian = sparse.coo_matrix(
        (np.concatenate((g, g, -g, -g)), (np.concatenate((a, b, a, b)), np.concatenate((a, b, b, a)))),
        shape=(size, size),
    ).tocsc()
    interior = laplacian[ns:, ns:]
    coupling = laplacian[ns:, :ns]
    del laplacian
    factor = linalg.splu(interior, permc_spec=field_solver.ORDERING)

    potential = np.zeros(size)
    excited_sum = np.zeros(size - ns)
    charge = np.empty((nm, ns))
    floating_v = np.empty((nm - ns, ns))
    max_defect = 0.

    def integrate_flux():
        flux = g * (potential[a] - potential[b])
        return np.bincount(a, weights=flux, minlength=size) - np.bincount(b, weights=flux, minlength=size)

    for j in range(ns):
        potential[:ns] = 0.
        potential[j] = 1.
        if j == ns - 1:
            potential[ns:] = 1. - excited_sum
        else:
            potential[ns:] = factor.solve(-coupling[:, j].toarray().ravel())
            # Refine with the same factor using an independently integrated
            # Gauss-law residual. This avoids cancellation in L_II @ V - rhs.
            potential[ns:] -= factor.solve(integrate_flux()[ns:])
            excited_sum += potential[ns:]
        floating_v[:, j] = potential[ns:nm]
        q = integrate_flux()
        max_defect = max(max_defect, float(np.max(np.abs(q[ns:]))))
        charge[:, j] = q[:nm] * EPSILON_0_F_PER_M

    matrix, fill_charge = charge[:ns], charge[ns:]
    if not np.all(np.isfinite(charge)) or np.any(np.diag(matrix) <= 0):
        raise ValueError('nonfinite capacitance or disconnected retained terminal')
    scale = np.max(np.abs(matrix))
    # Also test the largest interior Gauss-law defect against terminal charge.
    gauss_residual = max(max_defect * EPSILON_0_F_PER_M, np.max(np.abs(charge.sum(axis=0)))) / scale
    floating_residual = np.max(np.abs(fill_charge), initial=0.) / scale
    _require(gauss_residual < TOLERANCE and floating_residual < TOLERANCE,
             f'Gauss-law or fill neutrality failure ({gauss_residual:.6g}, {floating_residual:.6g})')
    return FloatingSolution(terminals, matrix, floating_terminals, floating_v, fill_charge,
                            ids.size, nd, float(gauss_residual), float(floating_residual))


@dataclass(frozen=True)
class Section:
    """A canonical geometry with named terminals and tile IDs on the same mesh."""

    grid: complete_mesh.Grid
    names: tuple[str, ...]
    signal_count: int

    @property
    def rectangles(self):
        return tuple(replace(rect, terminal=name) for rect, name in zip(self.grid.mesh[2], self.names, strict=True))

    def solve(self, *, omit=(), bands=None):
        x, y, _, dielectrics, boundaries = self.grid.mesh
        rectangles = self.rectangles
        return solve_floating_fill(x, y, rectangles[:self.signal_count],
                                   [r for r in rectangles[self.signal_count:] if r.terminal not in omit],
                                   dielectrics if bands is None else bands, boundaries)

    def explicit(self, *, grounded=False):
        x, y, _, bands, boundaries = self.grid.mesh
        rectangles = self.rectangles
        if grounded:
            rectangles = rectangles[:self.signal_count] + tuple(
                replace(r, terminal=SUBSTRATE) for r in rectangles[self.signal_count:])
        return field_solver.solve(x, y, rectangles, bands, boundaries)


def _environments(stack):
    oxide = stack['field_oxide_reference']
    depth = rules.positive(oxide['depth_nm']['value'], 'field oxide depth')
    bands = [(0, depth, rules.positive(oxide['eps_r']['value'], 'field oxide permittivity'))]
    environments = {}
    for row in stack['rows']:
        bottom, top = (row[face]['value'] + depth for face in ('bottom_nm', 'top_nm'))
        bands.append((bottom, top, rules.positive(row['eps_r']['value'], 'dielectric permittivity')))
        if row.get('layer') in LAYERS and row['type'] == 'conductor':
            environments[row['layer']] = Environment(top - bottom, bottom, None, tuple(bands))
        if len(environments) == len(LAYERS):
            break
    return environments


def _fill_ranges():
    engine = FillEngine()
    return {layer: engine.parameter_ranges(layer) for layer in LAYERS}


def _geometry_key(wires, tiles):
    # Translate away absolute lateral position and remove input ordering as a
    # cache dimension, preserving each signal's identity and each tile's extent.
    origin = min(wire[2] for wire in (*wires, *tiles))

    def relative(items):
        return tuple(sorted((name, layer, left - origin, right - origin) for name, layer, left, right in items))

    return relative(wires), relative(tiles)


def _section(key, environments, resolution):
    wires, tiles = key
    geometry = (*wires, *tiles)
    grid = complete_mesh.grid([(layer, a, b) for _, layer, a, b in geometry], environments, resolution)
    return Section(grid, tuple(name for name, *_ in geometry), len(wires))


def _coupon(environments, ranges, count, multilayer=False, resolution=RESOLUTION):
    width, clearance = (ranges['metal1'][parameter][0] for parameter in ('tile_nm', 'gap_nm'))
    separation = width + 2 * clearance
    wires = [('aggressor', 'metal1', 0, width), ('victim', 'metal1', width + separation, 2 * width + separation)]
    layers = LAYERS[:3] if multilayer else LAYERS[:1]
    pitch = max(ranges[layer]['tile_nm'][0] + ranges[layer]['gap_nm'][0] for layer in layers)
    tiles = []
    for i in range(count):
        layer = layers[(i + 1) % len(layers)]
        tile = ranges[layer]['tile_nm'][0]
        left = width + clearance if i == 0 else -i * pitch
        tiles.append((f'fill{i}', layer, left, left + tile))
    return _section(_geometry_key(wires, tiles), environments, resolution)


def _invariants(solution):
    matrix = solution.matrix_F_per_m
    scale = np.max(np.abs(matrix))
    off_diagonal = matrix[~np.eye(len(matrix), dtype=bool)]
    metrics = {
        'symmetry': float(np.max(np.abs(matrix - matrix.T)) / scale),
        'charge_conservation': float(np.max(np.abs(matrix @ np.ones(len(matrix)))) / scale),
        'min_eigenvalue_relative': float(np.linalg.eigvalsh((matrix + matrix.T) / (2 * scale))[0]),
        'max_off_diagonal_F_per_m': float(np.max(off_diagonal)),
        'gauss_residual': solution.gauss_residual,
        'floating_residual': solution.floating_residual,
    }
    _require(max(metrics[key] for key in ('symmetry', 'charge_conservation', 'gauss_residual',
                                           'floating_residual')) < TOLERANCE, 'conservation or symmetry failure')
    _require(metrics['min_eigenvalue_relative'] >= -TOLERANCE, 'Maxwell matrix is not positive semidefinite')
    _require(metrics['max_off_diagonal_F_per_m'] <= OFF_DIAGONAL_LIMIT, 'positive Maxwell off-diagonal')
    return metrics


def _ordered_matrix(explicit, terminals):
    order = [explicit.terminals.index(name) for name in terminals]
    return explicit.matrix_F_per_m[np.ix_(order, order)]


def _explicit_schur(section, sparse_solution):
    matrix = _ordered_matrix(section.explicit(), sparse_solution.terminals + sparse_solution.floating_terminals)
    n = len(sparse_solution.terminals)
    return matrix[:n, :n] - matrix[:n, n:] @ np.linalg.solve(matrix[n:, n:], matrix[n:, :n])


def _relative_error(actual, reference):
    return float(np.max(np.abs(actual - reference)) / np.max(np.abs(reference)))


def _compare(actual, reference):
    error = _relative_error(actual, reference)
    _require(error < TOLERANCE, f'capacitance agreement failed (relative error {error:.6g})')
    return error


def _coupons(environments, ranges):
    equivalence = []
    for multilayer in (False, True):
        for count in (1, 2, 4, 8):
            section = _coupon(environments, ranges, count, multilayer)
            solution = section.solve()
            equivalence.append({
                'geometry': 'multilayer' if multilayer else 'coplanar', 'floating_tiles': count,
                'mesh_cells': solution.mesh_cells,
                'relative_error': _compare(solution.matrix_F_per_m, _explicit_schur(section, solution)),
                **_invariants(solution),
            })

    bridge = _coupon(environments, ranges, 1)
    floating = bridge.solve()
    empty = bridge.solve(omit=floating.floating_terminals).matrix_F_per_m
    filled = floating.matrix_F_per_m
    grounded = _ordered_matrix(bridge.explicit(grounded=True), floating.terminals)
    i, j = (floating.terminals.index(name) for name in ('victim', 'aggressor'))
    _require(empty[i, i] < filled[i, i] < grounded[i, i], 'variational capacitance ordering failed')
    _require(abs(filled[i, j]) > abs(empty[i, j]), 'a floating bridge did not increase coupling')
    variational = {'no_fill_F_per_m': float(empty[i, i]), 'floating_F_per_m': float(filled[i, i]),
                   'grounded_F_per_m': float(grounded[i, i]), 'mutual_no_fill_F_per_m': float(-empty[i, j]),
                   'mutual_floating_F_per_m': float(-filled[i, j])}

    refinement = []
    for resolution in (12, 16, 24):
        solution = _coupon(environments, ranges, 1, resolution=resolution).solve()
        refinement.append({'resolution': resolution, 'mesh_cells': solution.mesh_cells,
                           'C_total_F_per_m': float(solution.matrix_F_per_m[i, i])})
    a, b, c = (entry['C_total_F_per_m'] for entry in refinement)
    error = abs(c - b) / c
    _require(error < REFINEMENT_LIMIT and ((a <= b <= c) or (a >= b >= c))
             and abs(c - b) <= abs(b - a), 'mesh refinement did not converge')
    return {'equivalence': equivalence, 'variational': variational, 'refinement': refinement,
            'refinement_relative_change': error}


def _route_geometry(layer, ranges):
    widths = {name: ranges[name]['tile_nm'][0] for name in LAYERS}
    width = widths[layer]
    longitudinal_tile = max(widths.values())
    clearance = max(ranges[name]['gap_nm'][0] for name in LAYERS)
    pitch = longitudinal_tile + clearance
    wire_pitch = width + longitudinal_tile + 2 * clearance
    lateral_order = ('signal', 'aggressor', 'victim')
    wires = [(name, layer, i * wire_pitch, i * wire_pitch + width) for i, name in enumerate(lateral_order)]
    # Aligned rectangular tiles have the layer's minimum transverse width
    # and a common longitudinal length (the largest layer's minimum width).
    # Our route and tiles use the narrow-width regime of the fill/spacing rules.
    right = wires[-1][2] + longitudinal_tile + clearance
    tiles = []
    for metal, tile_width in widths.items():
        if metal == layer:
            inner = tuple(end + clearance for _, _, _, end in wires[:-1])
        else:
            # Align the tile with each wire's left edge in projection. The
            # shipped dielectric stack separates the different metal layers.
            inner = tuple(start for _, _, start, _ in wires)
        starts = (-2 * pitch, -pitch, *inner, right, right + pitch)
        tiles.extend((f'fill_{metal}_{i}', metal, start, start + tile_width)
                     for i, start in enumerate(starts))
    return _geometry_key(wires, tiles), width, longitudinal_tile, clearance


def _bays(tile, gap):
    """Pattern the span with full tiles and insulating gaps, ending in a gap."""
    pitch = tile + gap
    count, tail = divmod(LENGTH_NM, pitch)
    result = [(True, tile), (False, gap)] * count
    if tail:
        result[-1] = (False, gap + tail)
    return result


def _rc_metrics(matrices, bays, resistance_per_nm, corner):
    scale = float(corner.interconnect_c_multiplier)
    resistance_per_nm *= float(corner.metal_sheet_r_multiplier)
    # F/m times nm times 1e6 converts to fF.
    integrated = np.zeros_like(matrices[False])
    elapsed_resistance = 0.
    delay = np.zeros(len(WIRES))
    for filled, length in bays:
        cap = matrices[filled] * (length * scale * 1e6)
        integrated += cap
        resistance = resistance_per_nm * length
        # First moment of the pi ladder with ideal drivers and quiet neighbors.
        # Its endpoint shunts each carry half of this bay's Maxwell diagonal.
        delay += np.diag(cap)[:-1] * (elapsed_resistance + resistance / 2) * 1e-3
        elapsed_resistance += resistance
    return {
        'R_ohm': elapsed_resistance,
        'conductors': {
            name: {'C_total_fF': float(integrated[i, i]), 'C_gnd_fF': float(-integrated[i, -1]),
                   'tau_ps': float(delay[i])}
            for i, name in enumerate(WIRES)
        },
        'C_coup_fF': float(-integrated[WIRES.index('victim'), WIRES.index('aggressor')]),
        'maxwell_fF': integrated.tolist(),
    }


def _spice_subcircuit(layer, corner, matrices, bays, resistance_per_nm):
    cap_per_nm = {filled: matrix * (float(corner.interconnect_c_multiplier) * 1e-9)
                  for filled, matrix in matrices.items()}
    resistance_per_nm *= float(corner.metal_sheet_r_multiplier)
    name = f'postfill_100um_m{layer.removeprefix("metal")}_{corner.selector}'
    pins = ' '.join(f'{wire}_{end}' for end in ('in', 'out') for wire in WIRES)
    yield f'.subckt {name} {pins} substrate'

    def node(wire, index):
        suffix = 'in' if index == 0 else 'out' if index == len(bays) else str(index)
        return f'{wire}_{suffix}'

    def shunts(i, cap):
        for a, first in enumerate(WIRES):
            for b, second in enumerate((*WIRES, SUBSTRATE)):
                if b > a and cap[a, b] < 0:
                    other = SUBSTRATE if second == SUBSTRATE else node(second, i)
                    yield f'C{i}_{a}_{b} {node(first, i)} {other} {-cap[a, b]:.15e}'

    previous = np.zeros_like(matrices[False])
    for i, (filled, length) in enumerate(bays):
        resistance = resistance_per_nm * length
        for wire in WIRES:
            yield f'R{i}_{wire} {node(wire, i)} {node(wire, i + 1)} {resistance:.15e}'
        half = cap_per_nm[filled] * (length / 2)
        yield from shunts(i, previous + half)
        previous = half
    yield from shunts(len(bays), previous)
    yield f'.ends {name}'
    yield ''


@dataclass(frozen=True)
class PostfillRC:
    metrics: dict
    spice: bytes
    runtime_ns: dict
    # Retain the representative populated section for destructive re-extraction.
    control_section: Section
    control_solution: FloatingSolution


def extract_postfill_rc_100um(*, resolution=RESOLUTION):
    """Integrate three parallel wires on each of M1–M4 and at all wire corners.

    The victim is adjacent to the aggressor. The signal is the third wire.
    The wire terminals are alphabetical in storage and in the ladder port
    list, while lateral order is signal, aggressor, victim. The field model
    integrates translationally uniform slices and assumes no end fringing.

    With the signal left edge at x=0, wire left edges are 0, P and 2P, where
    P = W + L + 2G. W is the routed width, L the largest minimum tile width
    (140 nm), and G the largest minimum clearance (140 nm). Each layer's
    tiles use its minimum width T (65, 70, 70, 140 nm for M1 through M4)
    and length L, alternating with gaps of length G at pitch L + G.
    There are 357 full pitches from the input, with the last gap absorbing
    the remaining 40 nm.
    Each populated bay has two outer tiles on each side per layer. Their
    left edges are -2(L+G), -(L+G), 2P+L+G, and 2P+2(L+G).
    On the routed layer, two more tiles start at W+G and P+W+G in the
    inter-wire gaps. On every other modeled layer, three tiles start at
    0, P and 2P, overlapping the wire footprints in projection. The
    shipped stack puts the metal faces at 470–600, 720–860, 980–1120
    and 1240–1520 nm above the substrate, with 120 nm interlayer gaps.
    This puts projected tiles overhead on M2–M4 for M1, on M3–M4 for M2,
    and on M4 for M3. M4 has lateral fill and projected tiles below on
    M1–M3, with no modeled metal above it.
    """
    if type(resolution) is not int or resolution < 7:
        raise ValueError('resolution must be an integer of at least seven')
    began = perf_counter_ns()
    stack = rules.load_stack()
    table = rules.build_rule_table(stack)
    environments, ranges = _environments(stack), _fill_ranges()
    corner_table = corners.parse_corners((ROOT / CORNER_FILE).read_bytes(), CORNER_FILE)
    solved = {}
    timings = {}
    report = {}
    spice = ['* ZPDK45 100 um distributed post-fill wire coupons',
             '* Ports: aggressor_in signal_in victim_in aggressor_out signal_out victim_out substrate', '']
    for layer in LAYERS:
        key, width, tile, gap = _route_geometry(layer, ranges)
        section = _section(key, environments, resolution)
        bays = _bays(tile, gap)
        empty = (key[0], ())
        for section_key, populated in ((key, True), (empty, False)):
            # Use identical cells for both members of this variational comparison.
            # Include the mesh anchors in the cache key for an empty bay.
            cache_key = (section_key, key, resolution)
            if cache_key not in solved:
                start = perf_counter_ns()
                solution = section.solve(omit=() if populated else section.names[section.signal_count:])
                timings[f'{layer}.{"populated" if populated else "gap"}'] = perf_counter_ns() - start
                solved[cache_key] = solution
        filled, unfilled = (solved[(geometry, key, resolution)] for geometry in (key, empty))
        _require(len(filled.floating_terminals) >= 20, 'populated bay has fewer than 20 floating tiles')
        matrices = {True: filled.matrix_F_per_m, False: unfilled.matrix_F_per_m}
        _require(np.all(np.diag(matrices[True]) > np.diag(matrices[False])),
                 f'{layer} floating fill failed to increase total capacitance')
        report[layer] = {
            'width_nm': width, 'tile_length_nm': tile, 'min_clearance_nm': gap, 'pitch_nm': tile + gap,
            'populated_bays': sum(populated for populated, _ in bays), 'bays': len(bays),
            'populated_length_nm': sum(length for populated, length in bays if populated),
            'mesh_cells': filled.mesh_cells, 'floating_tiles': len(filled.floating_terminals),
            'dielectric_cells': {'populated': filled.dielectric_cells, 'gap': unfilled.dielectric_cells},
            'invariants': {'populated': _invariants(filled), 'gap': _invariants(unfilled)},
            'corners': {},
        }
        resistance_per_nm = rules.wire_resistance(table, layer, 1, width)
        for corner_name in CORNERS:
            corner = corner_table[corner_name]
            pre = _rc_metrics(dict.fromkeys((True, False), matrices[False]), bays, resistance_per_nm, corner)
            post = _rc_metrics(matrices, bays, resistance_per_nm, corner)
            for name in WIRES:
                before = pre['conductors'][name]['C_total_fF']
                after = post['conductors'][name]['C_total_fF']
                post['conductors'][name]['fill_delta_pct'] = 100 * (after / before - 1)
            report[layer]['corners'][corner_name] = {'pre_fill': pre, 'post_fill': post}
            spice.extend(_spice_subcircuit(layer, corner, matrices, bays, resistance_per_nm))
    spice_bytes = ('\n'.join(spice) + '\n').encode('ascii')
    metrics = {'length_nm': LENGTH_NM, 'resolution': resolution, 'unique_solves': len(solved), 'layers': report}
    return PostfillRC(metrics, spice_bytes, {'extraction': perf_counter_ns() - began, 'sections': timings},
                      section, filled)


def _rejected_capacitance(actual, reference):
    try:
        _compare(actual, reference)
    except Regression:
        return {'status': 1, 'relative_error': _relative_error(actual, reference)}
    raise Regression('planted capacitance regression passed the agreement gate')


def _physical_controls(extraction, environments):
    section, solution = extraction.control_section, extraction.control_solution
    matrix = solution.matrix_F_per_m
    victim = solution.terminals.index('victim')
    substrate = solution.terminals.index(SUBSTRATE)
    grounded = _ordered_matrix(section.explicit(grounded=True), solution.terminals)
    _require(-grounded[victim, substrate] > -matrix[victim, substrate], 'grounded fill did not add ground capacitance')
    grounding = _rejected_capacitance(grounded, matrix)
    grounding['excess_ground_F_per_m'] = float(matrix[victim, substrate] - grounded[victim, substrate])

    # Omit the same-layer tile immediately beside the victim in every
    # populated bay and integrate the resulting deficit over the route.
    dropped = section.solve(omit=('fill_metal4_3',)).matrix_F_per_m
    _require(dropped[victim, victim] < matrix[victim, victim], 'dropped tile did not lower post-fill capacitance')
    omission = _rejected_capacitance(dropped, matrix)
    populated_nm = extraction.metrics['layers']['metal4']['populated_length_nm']
    omission['postfill_deficit_fF_typ'] = float((matrix[victim, victim] - dropped[victim, victim]) * populated_nm * 1e6)

    x, y, _, bands, boundaries = section.grid.mesh
    rectangles = section.rectangles
    signals, tiles = rectangles[:section.signal_count], rectangles[section.signal_count:]
    short = replace(signals[victim], terminal=tiles[0].terminal)
    try:
        solve_floating_fill(x, y, signals, (short, *tiles[1:]), bands, boundaries)
    except ValueError as error:
        _require(str(error) == 'overlapping distinct conductors', f'shorted fill hit the wrong guard: {error}')
    else:
        raise Regression('shorted fill was accepted')

    # Change only the ILD above M1, keeping its faces and the mesh intact.
    top = environments['metal1'].height + environments['metal1'].thickness
    altered = [(low, high, epsilon * 1.15 if low == top else epsilon) for low, high, epsilon in bands]
    tampered = section.solve(bands=altered).matrix_F_per_m
    return {'grounded_fill_mismodel': grounding, 'dropped_fill_tile': omission,
            'shorted_fill_to_signal': {'status': 2},
            'dielectric_permittivity_tamper': _rejected_capacitance(tampered, matrix)}


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _decode_receipt(raw):
    data = parse_json(raw)
    if not isinstance(data, dict) or type(data.get('schema')) is not int or data['schema'] != 1:
        raise ValueError('unsupported receipt schema')
    if raw != receipt_io.canonical(data):
        raise ValueError('receipt JSON is not canonical')
    return data


def _check_shape(actual, expected, label):
    if type(actual) is not type(expected):
        raise ValueError(f'{label}: unexpected JSON type')
    if isinstance(expected, dict):
        if actual.keys() != expected.keys():
            raise ValueError(f'{label}: unexpected JSON keys')
        for key in expected:
            _check_shape(actual[key], expected[key], f'{label}.{key}')
    elif isinstance(expected, list):
        if len(actual) != len(expected):
            raise ValueError(f'{label}: unexpected list length')
        for i, (value, wanted) in enumerate(zip(actual, expected, strict=True)):
            _check_shape(value, wanted, f'{label}[{i}]')


def _receipt():
    extraction = extract_postfill_rc_100um()
    environments = _environments(rules.load_stack())
    return extraction, environments, {
        'schema': 1,
        'method': 'finite-volume sparse Schur',
        'ordering': field_solver.ORDERING,
        'inputs_sha256': {path.as_posix(): _digest((ROOT / path).read_bytes()) for path in INPUTS},
        'coupons': _coupons(environments, _fill_ranges()),
        'extraction': extraction.metrics,
        'spice_sha256': _digest(extraction.spice),
        'controls': None,
    }


REFUSAL_PROBES = (
    'existing_output', 'symlink_path', 'symlink_file', 'duplicate_key', 'invalid_utf8',
    'nan', 'infinity', 'negative_infinity', 'infinite_exponent', 'boolean_integer',
    'world_writable', 'shared_group', 'foreign_owner', 'named_access_acl', 'named_default_acl',
)


def _hardening_expected(seed_digest):
    return {'status': 0, **dict.fromkeys(REFUSAL_PROBES, 2),
            'upg_0775_umask_0002': 0, 'hashseed_1_42': 0, 'seed_receipt_sha256': seed_digest}


def _hardening_probes(work, record):
    canonical = receipt_io.canonical(record)
    refusal = receipt_io.require_refusal

    def publish(path):
        with receipt_io.stage_output(path) as stage:
            receipt_io.write_private_file(stage / RECEIPT, canonical)

    existing = work / 'existing'
    publish(existing)
    results = {'existing_output': refusal(lambda: publish(existing), FileExistsError)}
    _require(receipt_io.receipt_bytes(existing) == canonical, 'no-replace publication changed an existing receipt')
    alias = work / 'alias'
    alias.symlink_to(existing, target_is_directory=True)
    results['symlink_path'] = refusal(lambda: receipt_io.receipt_bytes(alias / '..' / existing.name))
    (work / 'file_link').mkdir(mode=0o700)
    (work / 'file_link' / RECEIPT).symlink_to(existing / RECEIPT)
    results['symlink_file'] = refusal(lambda: receipt_io.receipt_bytes(work / 'file_link'))

    malformed = {
        'duplicate_key': b'{"schema":1,"schema":1}',
        'invalid_utf8': b'{"schema":1,"a":"\xff"}',
        'nan': b'{"schema":NaN}',
        'infinity': b'{"schema":Infinity}',
        'negative_infinity': b'{"schema":-Infinity}',
        'infinite_exponent': b'{"schema":1e999}',
        'boolean_integer': receipt_io.canonical({**record, 'schema': True}),
    }
    for name, raw in malformed.items():
        results[name] = refusal(lambda: _decode_receipt(raw))

    insecure = work / 'insecure'
    insecure.mkdir()
    with receipt_io.open_directory(insecure) as fd:
        os.fchmod(fd, 0o777)
        results['world_writable'] = refusal(lambda: publish(insecure / 'receipt'))
        os.fchmod(fd, 0o775)
        user = pwd.getpwuid(os.geteuid())
        with patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[user.pw_name, 'other_member'])):
            results['shared_group'] = refusal(lambda: publish(insecure / 'receipt'))
        with patch.object(os, 'fstat', return_value=SimpleNamespace(st_uid=os.geteuid() + 1)):
            results['foreign_owner'] = refusal(lambda: receipt_io.trusted_parent(fd))

        # Linux ACL v2 with a named UID. Use the mapped UID in a user namespace.
        entries = ((1, 7, -1), (2, 7, os.geteuid()), (4, 5, -1), (16, 5, -1), (32, 5, -1))
        acl = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', tag, mode, uid & 0xffffffff)
                                             for tag, mode, uid in entries)
        os.fchmod(fd, 0o755)
        for kind in ('access', 'default'):
            attribute = f'system.posix_acl_{kind}'
            os.setxattr(fd, attribute, acl)
            try:
                results[f'named_{kind}_acl'] = refusal(lambda: publish(insecure / 'receipt'))
            finally:
                os.removexattr(fd, attribute)

        os.fchmod(fd, 0o775)
        previous = os.umask(0o002)
        try:
            with (patch.object(grp, 'getgrgid', return_value=SimpleNamespace(gr_mem=[user.pw_name])),
                  patch.object(pwd, 'getpwall', return_value=[user])):
                private = insecure / 'private'
                publish(private)
                _require(receipt_io.receipt_bytes(private) == canonical, 'UPG receipt failed its private readback')
        finally:
            os.umask(previous)
    results['upg_0775_umask_0002'] = 0

    # These children execute the complete reproducible extraction. Controls
    # are omitted in the children to avoid recursing into this probe.
    for seed in ('1', '42'):
        output = work / f'seed_{seed}'
        child = subprocess.run(
            [sys.executable, '-B', str(Path(__file__).resolve()), 'capture', '--out', str(output)],
            env=os.environ | PIN_ENV | {'PYTHONHASHSEED': seed}, capture_output=True, text=True, timeout=600,
        )
        if child.returncode == 1:
            raise Regression(f'hash seed {seed} capture failed: {child.stderr.strip()}')
        if child.returncode:
            raise ValueError(f'hash seed {seed} capture refused: {child.stderr.strip()}')
        _require(receipt_io.receipt_bytes(output) == canonical, f'hash seed {seed} changed receipt bytes')
    results.update(status=0, hashseed_1_42=0, seed_receipt_sha256=_digest(canonical))
    return results


def capture(path, *, run_controls=False):
    """Atomically publish a receipt, SPICE ladder and separate measured runtime."""
    start = perf_counter_ns()
    path = receipt_io.safe_path(path)
    with receipt_io.stage_output(path) as stage:
        # Keep the no-replace check at publication even when this test passes.
        if path.exists():
            raise FileExistsError(f'output already exists: {path}')
        extraction, environments, record = _receipt()
        if run_controls:
            controls = _physical_controls(extraction, environments)
            # stage_output supplies a pinned procfs path. The probe CLI uses
            # the equivalent lexical path so its no-symlink gate still applies.
            with TemporaryDirectory(prefix='hardening-', dir=path.parent / stage.name) as directory:
                controls['hardening_probes'] = _hardening_probes(Path(directory), record)
            record['controls'] = controls
        runtime = {**extraction.runtime_ns, 'capture': perf_counter_ns() - start}
        for name, raw in ((RECEIPT, receipt_io.canonical(record)), (SPICE, extraction.spice),
                          (RUNTIME, receipt_io.canonical(runtime))):
            receipt_io.write_private_file(stage / name, raw)


def verify(path, *, allow_partial=False):
    """Replay the physics and physical controls against the shipped inputs.

    Check the recorded hardening probe verdicts against the sealed receipt
    schema. Filesystem mutation probes run during capture only.
    """
    with receipt_io.receipt_directory(path) as directory:
        if set(os.listdir(directory)) != {RECEIPT, SPICE, RUNTIME}:
            raise ValueError('unexpected receipt inventory')
        raw, spice, time_raw = (receipt_io.read_file(directory, name, limit=FILE_LIMIT, private=True)
                                for name in (RECEIPT, SPICE, RUNTIME))
    actual = _decode_receipt(raw)
    if 'controls' not in actual or (actual['controls'] is None and not allow_partial):
        raise ValueError('a complete receipt with controls is required')
    timings = parse_json(time_raw)
    timing_fields = {f'{layer}.{bay}' for layer in LAYERS for bay in ('populated', 'gap')}
    timing_schema = {'extraction': 0, 'capture': 0, 'sections': dict.fromkeys(timing_fields, 0)}
    _check_shape(timings, timing_schema, 'runtime')
    if (time_raw != receipt_io.canonical(timings)
            or not 0 < sum(timings['sections'].values()) <= timings['extraction'] <= timings['capture']
            or any(t <= 0 for t in timings['sections'].values())):
        raise ValueError('invalid measured runtime')

    extraction, environments, expected = _receipt()
    if actual['controls'] is not None:
        expected['controls'] = {
            **_physical_controls(extraction, environments),
            'hardening_probes': _hardening_expected(_digest(receipt_io.canonical(expected))),
        }
    _check_shape(actual, expected, RECEIPT)
    _require(raw == receipt_io.canonical(expected), 'receipt disagrees with replayed extraction or control results')
    _require(spice == extraction.spice, 'SPICE differs from the replayed ladder')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    create = commands.add_parser('capture')
    create.add_argument('--out', type=Path, required=True)
    create.add_argument('--run-controls', action='store_true')
    audit = commands.add_parser('verify')
    audit.add_argument('--receipt', type=Path, required=True)
    audit.add_argument('--allow-partial', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.command == 'capture':
            capture(args.out, run_controls=args.run_controls)
        else:
            verify(args.receipt, allow_partial=args.allow_partial)
    except (Regression, receipt_io.Regression) as error:
        print(f'FAIL: {error}', file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, ArithmeticError) as error:
        print(f'Refused: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
