#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Size a three-domain M4–M10 trunk from JSON or TOML.

The input has a die table (width_um, height_um) and domains.VDDC,
domains.VDDIO and domains.VDDA tables (I_max_ma, ir_max_mv). The report is
JSON. Give that report to verify-zpdn to recheck its geometry and results.
Both commands accept --out to write their JSON to a new file.

Each rail uses one stripe per layer across the die width. End arrays join
the stripes to M10 pads and loads. Four equally spaced lanes hold three
separate supply rails and their shared VSS return. Pads are ideal voltage
references, arrays are lumped at equipotential stripe ends, and the model
covers the trunks between those ends. Drops include simultaneous peak loads.
Each layer's stripe is centered on its rail's reported y coordinate. Within
an end array, cut rows run across the narrower adjacent stripe and columns
run inward from the pad or load end.
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import argparse
from dataclasses import dataclass
import json
import math
import os
import tomllib
import numpy as np

from generators.klayout.release import loads_strict
from generators.pcells.tapvia import Inputs, ROOT
from generators.pex.corners import FILENAME, parse_corners
from generators.pex.rules import number, positive

PORTS = ('VDDC', 'VDDIO', 'VDDA')
RAILS = (*PORTS, 'VSS')
METALS = tuple(f'metal{i}' for i in range(4, 11))
VIAS = tuple(f'via{i}' for i in range(4, 10))
REL_LIMIT = 1e-9
KCL_REPORT_ATOL = 1e-10
# Allow roundoff in reports from the earlier BLAS-based solver.
KCL_REPORT_RTOL = 1e-9
SYMMETRY_LIMIT_OHM = 1e-12


@dataclass(frozen=True)
class Metal:
    minimum_nm: float
    clearance_nm: float
    thickness_um: float
    sheet_ohm: float


@dataclass(frozen=True)
class Via:
    size_nm: float
    pitch_nm: float
    enclosure_nm: float
    cut_ohm: float

    def span(self, count):
        return 2*self.enclosure_nm + self.size_nm + (count-1)*self.pitch_nm

    def max_count(self, span_nm):
        return 1 + math.floor((span_nm-self.span(1))/self.pitch_nm)

    def end_columns(self, length_nm, target):
        spacing = self.pitch_nm - self.size_nm
        available = self.end_clearance(length_nm, 1, 1) - spacing
        total = 2 + math.floor(available/self.pitch_nm)
        maximum = min(target, self.max_count(length_nm/2))
        # Clearance depends on the sum. Split columns as evenly as possible
        # to minimize the two series cut resistances for that sum.
        pad = min(maximum, total//2)
        return pad, min(maximum, total-pad)

    def end_clearance(self, length_nm, pad_cols, load_cols):
        return length_nm - self.span(pad_cols) - self.span(load_cols) + 2*self.enclosure_nm


class Technology:
    def __init__(self, root):
        inputs = Inputs(root)
        rows = {r.get('layer', r.get('via_layer')): r for r in inputs.stack}
        path = inputs.root / 'tech' / FILENAME
        self.corners = parse_corners(path.read_bytes(), path)
        self.grid_nm = float(inputs.grid*inputs.dbu_nm)
        self.metals = {}
        for layer in METALS:
            row = rows[layer]
            # Reserve the largest wide-spacing tier for all neighboring lanes.
            clearance = max(inputs.rule(r['id']) for r in inputs.rules
                            if layer in r['layers'] and r['kind'] in ('space', 'wide_space'))
            minimum = math.ceil(float(inputs.value('width', layer)*inputs.dbu_nm) /
                                (2*self.grid_nm)) * (2*self.grid_nm)
            self.metals[layer] = Metal(minimum,
                                       float(clearance*inputs.dbu_nm),
                                       number(row['thickness_nm'], layer)/1000,
                                       number(row['sheet_res_ohm_sq'], layer))
        self.vias = {}
        for cut, lower, upper in zip(VIAS, METALS, METALS[1:]):
            size = inputs.value('cut_size', cut)
            # An all-sided landing on both adjacent metals covers the
            # opposite-side enclosure rule as well.
            boxes = [inputs.landing(layer, [(cut, (0, 0, size, size))])
                     for layer in (lower, upper)]
            enclosure = -min(box[0] for box in boxes)
            self.vias[cut] = Via(float(size*inputs.dbu_nm),
                                 float((size+inputs.value('space', cut))*inputs.dbu_nm),
                                 float(enclosure*inputs.dbu_nm),
                                 number(rows[cut]['via_res_ohm'], cut))
        # Project EM bounds. Preserve the earlier 1 mA per micrometre of M1
        # width and 0.25 mA per VIA1 cut as equivalent cross-section densities.
        self.metal_em = 1.0 / (number(rows['metal1']['thickness_nm'], 'metal1') / 1000)
        self.via_em = 0.25 / (number(rows['via1']['via_size_nm'], 'via1') / 1000)**2


def _budget(spec):
    result = {'die': {}, 'domains': {}}
    for key in ('width_um', 'height_um'):
        result['die'][key] = positive(spec['die'][key], f'die.{key}')
    if set(spec['domains']) != set(PORTS):
        raise ValueError(f'Expected exactly these domains: {", ".join(PORTS)}')
    for port in PORTS:
        result['domains'][port] = {
            key: positive(spec['domains'][port][key], f'{port}.{key}')
            for key in ('I_max_ma', 'ir_max_mv')}
    return result


def _die_geometry(budget, tech):
    width = positive(1000*budget['die']['width_um'], 'die width in nm')
    height = positive(1000*budget['die']['height_um'], 'die height in nm')
    centered_step = 2*tech.grid_nm
    length = math.floor(width / tech.grid_nm) * tech.grid_nm
    pitch = math.floor(height / (len(RAILS)*centered_step)) * centered_step
    return length, pitch


def _rail_currents(budget):
    currents = [budget['domains'][p]['I_max_ma'] for p in PORTS]
    positive(math.fsum(currents), 'total peak current')
    return currents


def _rail(widths, length_nm, tech, min_columns):
    arrays = {}
    for cut, lower, upper in zip(VIAS, METALS, METALS[1:]):
        via = tech.vias[cut]
        rows = via.max_count(min(widths[lower], widths[upper]))
        pad, load = via.end_columns(length_nm, max(min_columns, rows))
        arrays[cut] = {end: {'rows': rows, 'columns': columns}
                       for end, columns in (('pad', pad), ('load', load))}
    return {'widths_nm': widths, 'via_arrays': arrays}


def _validate_geometry(rails, length, pitch, tech):
    if set(rails) != set(RAILS):
        raise ValueError('Expected the three supply rails and VSS')
    for name in RAILS:
        widths, arrays = (rails[name][key] for key in ('widths_nm', 'via_arrays'))
        if set(widths) != set(METALS) or set(arrays) != set(VIAS):
            raise ValueError(f'{name}: expected M4–M10 and VIA4–VIA9')
        for layer, metal in tech.metals.items():
            w = positive(widths[layer], f'{name} {layer} width')
            if w % (2*tech.grid_nm) or not metal.minimum_nm <= w <= pitch - metal.clearance_nm:
                raise ValueError(f'{name} {layer}: width violates grid, clearance or die area')
        for cut, lower, upper in zip(VIAS, METALS, METALS[1:]):
            via = tech.vias[cut]
            if set(arrays[cut]) != {'pad', 'load'}:
                raise ValueError(f'{name} {cut}: expected pad and load arrays')
            for end in ('pad', 'load'):
                rows, columns = (arrays[cut][end][k] for k in ('rows', 'columns'))
                if any(type(n) is not int or n < 1 for n in (rows, columns)):
                    raise ValueError(f'{name} {cut}: array dimensions must be positive integers')
                if (rows > via.max_count(min(widths[lower], widths[upper]))
                        or columns > via.max_count(length/2)):
                    raise ValueError(f'{name} {cut}: array does not fit both metal landings')
            pad, load = (arrays[cut][end]['columns'] for end in ('pad', 'load'))
            if via.end_clearance(length, pad, load) < via.pitch_nm-via.size_nm:
                raise ValueError(f'{name} {cut}: insufficient inter-array clearance')


def _resistors(rail, length, tech, corner):
    metal_factor = float(corner.metal_sheet_r_multiplier)
    via_factor = float(corner.via_r_per_cut_multiplier)
    metal = [m.sheet_ohm * metal_factor * length / rail['widths_nm'][layer]
             for layer, m in tech.metals.items()]
    arrays = []
    for cut, via in tech.vias.items():
        cuts = rail['via_arrays'][cut]
        arrays.append(tuple(via.cut_ohm * via_factor / (cuts[end]['rows']*cuts[end]['columns'])
                            for end in ('pad', 'load')))
    return metal, arrays


def _reduce(metal, arrays):
    """Reduce from M4 up. Attribute resistance by dissipated power at 1 A."""
    total = metal[0]
    metal_loss, via_loss = total, 0.0
    for rung, (pad, load) in zip(metal[1:], arrays):
        path = pad + total + load
        lower_fraction = rung/(rung + path)
        metal_loss = (1-lower_fraction)**2 * rung + lower_fraction**2 * metal_loss
        via_loss = lower_fraction**2 * (pad + via_loss + load)
        total = lower_fraction * path
    return total, metal_loss, via_loss


def _transfer(values):
    """Supplies contribute on the diagonal and the common return to all ports."""
    return np.diag(values[:-1]) + values[-1]


def _dot(left, right):
    return math.fsum(a*b for a, b in zip(left, right))


def _solve_conductance(conductance, injection):
    """Solve the port excitations together by Gaussian elimination with partial pivoting."""
    system = [row + rhs for row, rhs in zip(conductance, injection)]
    size = len(system)
    ports = len(injection[0])
    for col in range(size):
        # Pick the first largest pivot so ties follow the stamped node order.
        pivot_index = max(range(col, size), key=lambda i: abs(system[i][col]))
        system[col], system[pivot_index] = system[pivot_index], system[col]
        pivot_row = system[col]
        pivot = pivot_row[col]
        if not math.isfinite(pivot) or pivot == 0:
            raise ValueError('Unreduced nodal conductance has an invalid pivot')
        for row in system[col+1:]:
            if row[col] == 0:
                continue
            factor = row[col]/pivot
            row[col] = 0.0
            for j in range(col+1, size+ports):
                row[j] -= factor*pivot_row[j]

    voltage = [[0.0]*ports for _ in range(size)]
    for i in range(size-1, -1, -1):
        row = system[i]
        for col in range(ports):
            tail = math.fsum(row[j]*voltage[j][col] for j in range(i+1, size))
            voltage[i][col] = (row[size+col]-tail)/row[i]
    return voltage


def _solve_kcl(rails, resistors, currents, tech):
    """Stamp every metal stripe and each end array, retaining all internal nodes."""
    # The ideal pad potentials are AC grounds for the transfer problem.
    internal = ((rail, side, layer) for rail in RAILS for side in ('pad', 'load')
                for layer in METALS if (side, layer) != ('pad', METALS[-1]))
    nodes = {key: i for i, key in enumerate(internal)}
    size = len(nodes)
    ground = size
    nodes.update({(rail, 'pad', METALS[-1]): ground for rail in RAILS})
    conductance = [[0.0]*size for _ in range(size)]
    injection = [[0.0]*len(PORTS) for _ in range(size)]
    branches = []

    def stamp(a, b, resistance, ma_capacity, label):
        g = 1/resistance
        for node in (a, b):
            if node != ground:
                conductance[node][node] += g
        if a != ground and b != ground:
            conductance[a][b] -= g
            conductance[b][a] -= g
        branches.append((a, b, g, ma_capacity, label))

    for name, (metal, arrays) in zip(RAILS, resistors):
        rail = rails[name]
        for layer, resistance in zip(METALS, metal):
            capacity = tech.metal_em * tech.metals[layer].thickness_um * rail['widths_nm'][layer]/1000
            stamp(nodes[name, 'pad', layer], nodes[name, 'load', layer],
                  resistance, capacity, f'{name} {layer}')
        for cut, lower, upper, values in zip(VIAS, METALS, METALS[1:], arrays):
            for side, resistance in zip(('pad', 'load'), values):
                a = rail['via_arrays'][cut][side]
                capacity = tech.via_em * (tech.vias[cut].size_nm/1000)**2 * a['rows']*a['columns']
                stamp(nodes[name, side, lower], nodes[name, side, upper], resistance,
                      capacity, f'{name} {cut} {side}')
    loads = [nodes[port, 'load', METALS[-1]] for port in PORTS]
    return_load = nodes['VSS', 'load', METALS[-1]]
    for col, load in enumerate(loads):
        injection[load][col] = 1.0
        injection[return_load][col] = -1.0

    def imbalance(drops):
        terms = [[[value] for value in row] for row in injection]
        for (a, b, g, _, _), drop in zip(branches, drops):
            for col, value in enumerate(drop):
                current = g*value
                if a != ground:
                    terms[a][col].append(-current)
                if b != ground:
                    terms[b][col].append(current)
        return [[math.fsum(port) for port in row] for row in terms]

    ground_voltage = [0.0]*len(PORTS)
    voltage = _solve_conductance(conductance, injection) + [ground_voltage]
    drops = [[v-w for v, w in zip(voltage[a], voltage[b])] for a, b, *_ in branches]
    # Refine using branch currents to avoid cancellation in the stamped
    # diagonal. Keep corrections separate through the voltage differences
    # so small drops across large via arrays retain their precision.
    correction = _solve_conductance(conductance, imbalance(drops)) + [ground_voltage]

    def voltage_difference(a, b):
        return [math.fsum((v, -w, dv, -dw))
                for v, w, dv, dw in zip(voltage[a], voltage[b], correction[a], correction[b])]

    drops = [voltage_difference(a, b) for a, b, *_ in branches]
    residual = max(abs(value) if math.isfinite(value) else math.inf
                   for row in imbalance(drops) for value in row)
    if residual > REL_LIMIT:
        raise ValueError('Unreduced nodal KCL residual exceeds 1e-9')
    demand = [(abs(_dot(drop, currents))*g/capacity, label)
              for (_, _, g, capacity, label), drop in zip(branches, drops)]
    transfer = [voltage_difference(load, return_load) for load in loads]
    return transfer, residual, max(demand)


def _verify(budget, rails, tech):
    length, pitch = _die_geometry(budget, tech)
    _validate_geometry(rails, length, pitch, tech)
    currents = _rail_currents(budget)
    results = {}
    for corner, factors in tech.corners.items():
        resistors = [_resistors(rails[rail], length, tech, factors) for rail in RAILS]
        reduced, metal, via = (_transfer(values) for values in zip(*(_reduce(*r) for r in resistors)))
        total = metal + via
        if not np.allclose(total, reduced, rtol=1e-12, atol=0):
            raise ValueError(f'{corner}: R_total differs from R_metal + R_via')
        kcl, residual, (em_fraction, em_branch) = _solve_kcl(rails, resistors, currents, tech)
        drops = [_dot(row, currents) for row in kcl]
        for port, drop in zip(PORTS, drops):
            if not math.isfinite(drop) or drop > budget['domains'][port]['ir_max_mv']:
                raise ValueError(f'{corner} {port}: independent KCL IR drop {drop:.9g} mV exceeds budget')
        if not math.isfinite(em_fraction) or em_fraction > 1:
            raise ValueError(f'{corner} {em_branch}: current-density bound exceeded')
        error = float(np.max(np.abs(total-kcl)/total))
        if (not math.isfinite(error) or error > REL_LIMIT
                or np.max(np.abs(total-total.T)) > SYMMETRY_LIMIT_OHM
                or np.linalg.eigvalsh(total)[0] <= 0):
            raise ValueError(f'{corner}: transfer resistance failed independent nodal KCL check')
        results[corner] = {
            'Z_pdn_ohm': total.tolist(), 'R_metal_ohm': metal.tolist(), 'R_via_ohm': via.tolist(),
            'ir_drop_mv': dict(zip(PORTS, drops)), 'max_rel_err': error,
            'kcl_residual_a': residual, 'peak_em_fraction': em_fraction,
        }
    return {'ports': list(PORTS), 'stripe_pitch_nm': pitch, 'trunk_length_nm': length,
            'stripe_center_y_nm': {name: (index+0.5)*pitch for index, name in enumerate(RAILS)},
            'via_rules_nm': {cut: {'cut_size': via.size_nm, 'cut_pitch': via.pitch_nm,
                                   'enclosure': via.enclosure_nm} for cut, via in tech.vias.items()},
            'metal_em_limit_ma_um2': tech.metal_em, 'via_em_limit_ma_um2': tech.via_em,
            'corners': results}


def synthesize(spec, *, root=ROOT):
    """Find a fitting layout and report only after the independent checks pass."""
    budget, tech = _budget(spec), Technology(root)
    length, pitch = _die_geometry(budget, tech)
    currents = _rail_currents(budget)
    limits = [budget['domains'][p]['ir_max_mv'] for p in PORTS]
    width_step = 2*tech.grid_nm
    maxima = {layer: math.floor((pitch - metal.clearance_nm) / width_step)
              for layer, metal in tech.metals.items()}
    if any(maxima[layer]*width_step < metal.minimum_nm for layer, metal in tech.metals.items()):
        raise ValueError('Available metal area cannot accommodate M4–M10 and their clearances')

    def sized_rail(count, min_columns):
        widths = {layer: max(metal.minimum_nm, min(count, maxima[layer])*width_step)
                  for layer, metal in tech.metals.items()}
        return _rail(widths, length, tech, min_columns)

    def valid_arrays(rail):
        return all(min(a.values()) >= 1
                   for ends in rail['via_arrays'].values() for a in ends.values())

    def fit(tracks, min_columns):
        rails = {name: sized_rail(count, min_columns) for name, count in zip(RAILS, tracks)}
        if not all(map(valid_arrays, rails.values())):
            return None
        for corner in tech.corners.values():
            resistors = [_resistors(rails[name], length, tech, corner) for name in RAILS]
            matrix, _, (em_fraction, _) = _solve_kcl(rails, resistors, currents, tech)
            drops = (_dot(row, currents) for row in matrix)
            if (any(not math.isfinite(drop) or drop > limit for drop, limit in zip(drops, limits))
                    or not math.isfinite(em_fraction) or em_fraction > 1):
                return None
        return rails

    def tighten(lo, hi, candidate, best):
        # EM loading can jump at via-count steps. Keep the actual feasible
        # layout for the upper bound throughout each search.
        while lo < hi:
            mid = (lo+hi)//2
            trial = candidate(mid)
            if trial is None:
                lo = mid+1
            else:
                hi, best = mid, trial
        return hi, best

    return_current = math.fsum(currents)
    # Each ladder step adds at most five rounding errors to its resistance.
    # The current split has relative sensitivity at most one to that path
    # resistance, so the bound for cascaded splits grows quadratically.
    em_roundoff = 4*len(METALS)**2 * math.ulp(1.0)

    def may_fit(count, columns, *, ir_only=False):
        # Column search uses identical rails. VSS carries the largest current.
        rail = sized_rail(count, columns)
        if not valid_arrays(rail):
            return False
        metal_caps = [tech.metal_em*m.thickness_um*rail['widths_nm'][layer]/1000
                      for layer, m in tech.metals.items()]
        via_caps = [min(tech.via_em*(via.size_nm/1000)**2 * a['rows']*a['columns']
                        for a in rail['via_arrays'][cut].values())
                    for cut, via in tech.vias.items()]
        for corner in tech.corners.values():
            metal, arrays = _resistors(rail, length, tech, corner)
            # Track peak EM demand per mA as each new layer divides the current.
            resistance, peak = metal[0], 1/metal_caps[0]
            for rung, (pad, load), upper_cap, via_cap in zip(metal[1:], arrays, metal_caps[1:], via_caps):
                path = pad + resistance + load
                lower = rung/(rung+path)
                peak = max(path/(rung+path)/upper_cap, lower*max(peak, 1/via_cap))
                resistance = lower*path
            if (any(resistance*(i+return_current) > v*(1+2*REL_LIMIT) for i, v in zip(currents, limits))
                    or (not ir_only and peak*return_current > 1+em_roundoff)):
                return False
        return True

    def find_columns(tracks):
        if fit(tracks, 2) is not None:
            return 2
        if fit(tracks, 1) is not None:
            return 1
        lo = 3
        hi = max(via.max_count(length/2) for via in tech.vias.values())
        if hi < lo:
            return None
        if fit(tracks, hi) is None:
            # Maximum columns give the lowest IR drop. EM can peak at either
            # end, so screen the interior in order before using the nodal solve.
            if not may_fit(tracks[0], hi, ir_only=True):
                return None
            return next((n for n in range(lo, hi)
                         if may_fit(tracks[0], n) and fit(tracks, n) is not None), None)
        # Retain a verified upper bound on the existing fast search path.
        while lo < hi:
            mid = (lo+hi)//2
            if fit(tracks, mid) is None:
                lo = mid+1
            else:
                hi = mid
        return lo

    for maximum in sorted({min(maxima.values()), max(maxima.values())}):
        tracks = [maximum]*len(RAILS)
        columns = find_columns(tracks)
        if columns is not None:
            rails = fit(tracks, columns)
            break
    else:
        raise ValueError('Available metal area cannot satisfy the high-corner IR/EM budgets')

    # Reduce supply and return widths together before allocating the
    # remaining IR margin, starting the individual passes with shared VSS.
    common, rails = tighten(1, maximum, lambda count: fit([count]*len(RAILS), columns), rails)
    tracks = [common]*len(RAILS)
    for i in reversed(range(len(tracks))):
        def candidate(count):
            return fit(tracks[:i] + [count] + tracks[i+1:], columns)

        tracks[i], rails = tighten(1, tracks[i], candidate, rails)
    return {'schema_version': 1, 'budget': budget, 'rails': rails, **_verify(budget, rails, tech)}


def verify_zpdn(report, *, root=ROOT):
    """Rebuild the unreduced network and audit the reported electrical results."""
    if type(report['schema_version']) is not int or report['schema_version'] != 1:
        raise ValueError('Expected PDN report schema version 1')
    budget = _budget(report['budget'])
    verified = _verify(budget, report['rails'], Technology(root))
    for key in ('ports', 'trunk_length_nm', 'stripe_pitch_nm', 'stripe_center_y_nm', 'via_rules_nm'):
        if report[key] != verified[key]:
            raise ValueError(f'Reported {key} does not match reconstructed geometry')
    for key in ('metal_em_limit_ma_um2', 'via_em_limit_ma_um2'):
        _check_report_numbers(report[key], verified[key], f'Reported {key}')
    if set(report['corners']) != set(verified['corners']):
        raise ValueError('Expected exactly the low, typ and high PDN report corners')
    for corner, result in verified['corners'].items():
        row = report['corners'][corner]
        for key in ('Z_pdn_ohm', 'R_metal_ohm', 'R_via_ohm'):
            _check_report_numbers(row[key], result[key], f'{corner}: reported {key}')
        label = f'{corner}: reported peak_em_fraction'
        _check_report_numbers(row['peak_em_fraction'], result['peak_em_fraction'],
                              label, rtol=KCL_REPORT_RTOL)
        if not 0 <= row['peak_em_fraction'] <= 1:
            raise ValueError(f'{label} is outside the current-density bound')
        for key in ('max_rel_err', 'kcl_residual_a'):
            label = f'{corner}: reported {key}'
            _check_report_numbers(row[key], result[key], label, atol=KCL_REPORT_ATOL)
            if not 0 <= float(row[key]) <= REL_LIMIT:
                raise ValueError(f'{label} is outside the KCL limit')
        if set(row['ir_drop_mv']) != set(PORTS):
            raise ValueError(f'{corner}: expected IR drops for all three ports')
        for port in PORTS:
            label = f'{corner}: reported ir_drop_mv for {port}'
            drop = row['ir_drop_mv'][port]
            _check_report_numbers(drop, result['ir_drop_mv'][port], label, rtol=KCL_REPORT_RTOL)
            if not 0 <= drop <= budget['domains'][port]['ir_max_mv']:
                raise ValueError(f'{label} is outside the IR budget')
    return verified


def _check_report_numbers(reported, expected, label, *, rtol=1e-12, atol=0):
    values = np.asarray(reported)
    if (values.shape != np.shape(expected) or values.dtype.kind not in 'iuf'
            or not np.allclose(values, expected, rtol=rtol, atol=atol)):
        raise ValueError(f'{label} disagrees with reconstructed PDN')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('synthesize', 'verify-zpdn'))
    parser.add_argument('input', type=Path, help='Current budget (JSON or TOML) or PDN report (JSON)')
    parser.add_argument('--out', type=Path, help='Write JSON to a new file instead of stdout')
    args = parser.parse_args(argv)
    try:
        data = args.input.read_text(encoding='utf-8')
        document = (tomllib.loads(data) if args.input.suffix == '.toml' else
                    loads_strict(data, source=str(args.input)))
        result = synthesize(document) if args.command == 'synthesize' else verify_zpdn(document)
        data = json.dumps(result, indent=2, allow_nan=False) + '\n'
        if args.out is None:
            sys.stdout.write(data)
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(args.out, flags, 0o666), 'w', encoding='utf-8') as stream:
                stream.write(data)
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, np.linalg.LinAlgError) as exc:
        parser.exit(1, f'{parser.prog}: {exc}\n')


if __name__ == '__main__':
    main()
