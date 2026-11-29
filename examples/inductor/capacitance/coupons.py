# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Run the nominal inductor cross-section experiment and print a JSON report."""
import json
from itertools import combinations

from env.python_requirement import require_python
if __name__ == '__main__':
    require_python()

import numpy as np

from generators.pex import closed_form
from generators.pex.coefficients import Coefficients, section
from generators.pex.field_solver import Rectangle, graded_axis, solve
from generators.pex.rules import ROOT, load_stack, plate_capacitance

# Project numerical settings, as in the kit's field-solver verification.
MESHES = (dict(resolution=24, extent=32), dict(resolution=48, extent=32),
          dict(resolution=48, extent=64))
# Weak next-nearest branches in triplets need more distance to the insulation.
TRIPLET_MESHES = (dict(resolution=24, extent=128), dict(resolution=48, extent=128),
                  dict(resolution=48, extent=256))
MESH_LIMIT_PERCENT = 1.0
DOMAIN_LIMIT_PERCENT = 0.2
MATRIX_LIMIT = 1e-9
F_PER_M_TO_FF_PER_UM = 1e9
F_TO_FF = 1e15


def dimensions(rules, layer, width_multiplier):
    """Use the base width and the applicable spacing for long facing runs."""
    base = layer.upper()
    width = width_multiplier * rules[f'{base}.1']['value']
    gaps = [rules[f'{base}.2']['value']]
    gaps.extend(
        rule['value'] for rule in rules.values()
        if rule['layers'] == [layer] and rule['kind'] == 'wide_space'
        and width > rule['conditions']['width_gt_nm']
    )
    return width, max(gaps)


def matrix_terms(solution):
    """Validate the full Maxwell matrix and turn its off-diagonals into branches."""
    matrix = solution.matrix_F_per_m
    diagonal = np.diag(matrix)
    scale = np.max(np.abs(matrix))
    if not np.all(np.isfinite(matrix)) or np.any(diagonal <= 0):
        raise ValueError('invalid Maxwell matrix or terminal total')
    if np.max(np.abs(matrix - matrix.T)) > scale * MATRIX_LIMIT:
        raise ValueError('Maxwell matrix is not reciprocal')
    if np.max(np.abs(matrix.sum(axis=1))) > scale * MATRIX_LIMIT:
        raise ValueError('Maxwell matrix does not conserve charge')
    if np.any(matrix - np.diag(diagonal) > scale * MATRIX_LIMIT):
        raise ValueError('negative capacitance branch')
    totals = {name: float(diagonal[i]) * F_PER_M_TO_FF_PER_UM
              for i, name in enumerate(solution.terminals)}
    branches = {
        # A spanning conductor can perfectly screen a terminal. Round a
        # positive off-diagonal from numerical noise back to zero.
        f'{a}:{b}': max(0.0, -float((matrix[i, j] + matrix[j, i]) / 2)) * F_PER_M_TO_FF_PER_UM
        for (i, a), (j, b) in combinations(enumerate(solution.terminals), 2)
    }
    return totals, branches


def crossover_section(lower, upper, finite_layer, width, resolution, extent):
    """Slice across one trace while the perpendicular trace spans the domain."""
    heights = {
        'metal9': (lower.height, lower.height + lower.thickness),
        'metal10': (upper.height, upper.height + upper.thickness),
    }
    vertical_gap = upper.height - heights['metal9'][1]
    features = [width, lower.height, lower.thickness, upper.thickness, vertical_gap]
    distance = extent * max(features)
    half_width = width / 2
    side = half_width + distance
    top = heights['metal10'][1] + distance
    bands = [*upper.bands[:-1], (upper.bands[-1][0], top, upper.bands[-1][2])]
    step = min(features + [b - a for a, b, _ in bands]) / resolution
    growth = 1 + 2 / resolution
    rectangles = []
    for layer, (bottom, ceiling) in heights.items():
        edge = half_width if layer == finite_layer else side
        rectangles.append(Rectangle(layer, -edge, bottom, edge, ceiling))
    x = graded_axis([-side, -half_width, half_width, side], step, growth)
    y = graded_axis([0, top, *(z for pair in heights.values() for z in pair),
                     *(z for a, b, _ in bands for z in (a, b))], step, growth)
    return solve(x, y, rectangles, bands, {'bottom': 'lower'})


def largest_change(previous, current):
    changes = {
        name: 0.0 if previous[name] == value else 100 * abs(previous[name] / value - 1)
        for name, value in current.items()
    }
    term = max(changes, key=changes.get)
    return {'percent': changes[term], 'term': term}


def convergence(sample, meshes):
    """Require each refinement to report the same terms before comparing values."""
    coarse, fine, large = (sample(**mesh) for mesh in meshes)
    comparisons = (('mesh', coarse, fine), ('domain', fine, large))
    for name, previous, current in comparisons:
        missing = previous.keys() - current.keys()
        extra = current.keys() - previous.keys()
        if missing or extra:
            raise ValueError(f'{name} refinement term mismatch '
                             f'(missing {sorted(missing)}, extra {sorted(extra)})')
    return large, {
        name: largest_change(previous, current) for name, previous, current in comparisons
    }


def is_converged(checks):
    """Require every section to meet both refinement limits."""
    return all(row['mesh']['percent'] <= MESH_LIMIT_PERCENT
               and row['domain']['percent'] <= DOMAIN_LIMIT_PERCENT for row in checks)


def closed_form_comparison(env, width, gap, straight):
    """Compare on the same homogeneous geometry and within the admitted bounds."""
    epsilons = {eps for _, _, eps in env.bands}
    if len(epsilons) != 1:
        return {'unavailable': 'layered dielectric'}
    epsilon, = epsilons
    base = (width, env.thickness, env.height)
    comparisons = {}

    def compare(name, formula, args, field):
        try:
            estimate = formula(*args)
        except ValueError as error:
            comparisons[name] = {'unavailable': str(error)}
            return
        estimate *= F_PER_M_TO_FF_PER_UM
        comparisons[name] = {
            'formula_fF_per_um': estimate, 'field_fF_per_um': field,
            'field_minus_formula_percent': 100 * (field / estimate - 1),
        }

    compare('isolated_fringe',
            lambda *args: closed_form.single_wire(*args)['fringe_F_per_m'],
            (*base, epsilon), straight[0]['isolated_fringe_fF_per_um'])
    pair = straight[1]['terms_fF_per_um']
    compare('pair_total', closed_form.two_wire_total, (*base, gap, epsilon),
            (pair['wire0'] + pair['wire1']) / 2)
    compare('pair_mutual', closed_form.two_wire_mutual, (*base, gap, epsilon),
            pair['wire0:wire1'])
    return comparisons


def parallel_coupons(env, width, gap, counts, meshes=MESHES, triplet_meshes=TRIPLET_MESHES):
    plate = env.plates(width)[0] * F_PER_M_TO_FF_PER_UM
    straight = []
    for count in counts:
        def sample(resolution, extent):
            totals, branches = matrix_terms(section(
                env, [width] * count, gap if count > 1 else None, resolution, extent))
            totals.pop('lower', None)
            return totals | branches

        terms, sensitivity = convergence(sample, triplet_meshes if count == 3 else meshes)
        # Branch keys follow the solver's lexical terminal order.
        wires = sorted(f'wire{i}' for i in range(count))
        expected = set(wires) | {f'{a}:{b}' for a, b in combinations(('lower', *wires), 2)}
        missing = expected - terms.keys()
        unexpected = terms.keys() - expected
        if missing or unexpected:
            raise ValueError(f'straight-section term mismatch for count={count} '
                             f'(missing {sorted(missing)}, unexpected {sorted(unexpected)})')
        row = {'count': count, 'terms_fF_per_um': terms, 'sensitivity': sensitivity}
        if count == 1:
            row['isolated_fringe_fF_per_um'] = terms['lower:wire0'] - plate
        straight.append(row)
    return {
        'wire_to_plane_gap_nm': env.height,
        'plate_fF_per_um': plate,
        'sections': straight,
        'closed_forms': closed_form_comparison(env, width, gap, straight),
    }


def crossover_coupons(stack, environments, plane, widths, meshes=MESHES):
    lower = environments.environment('metal9', plane)[2]
    upper = environments.environment('metal10', plane)[2]
    plate = plate_capacitance(stack, 'metal9', 'metal10',
                              widths['metal9'], widths['metal10']) * F_TO_FF
    slices = {}
    for finite, spanning in (('metal9', 'metal10'), ('metal10', 'metal9')):
        def sample(resolution, extent):
            _, branches = matrix_terms(crossover_section(
                lower, upper, finite, widths[finite], resolution, extent))
            return {'metal10:metal9': branches['metal10:metal9']}

        terms, sensitivity = convergence(sample, meshes)
        mutual = terms['metal10:metal9']
        extrusion_um = widths[spanning] / 1000
        slices[finite] = {
            'mutual_fF_per_um': mutual,
            'plate_fF_per_um': plate / extrusion_um,
            'slice_times_overlap_length_fF': mutual * extrusion_um,
            'sensitivity': sensitivity,
        }
    return {
        'return_plane': plane,
        'widths_nm': widths,
        'plate_fF': plate,
        'slices_by_finite_trace': slices,
    }


def run():
    stack = load_stack()
    rules = {row['id']: row for row in json.loads((ROOT / 'tech/rules.json').read_text())['rules']}
    environments = Coefficients()
    straight = []
    crossings = []
    # A double-width project control exercises the wide-run rule and gives
    # additional in-domain comparisons with the admitted homogeneous formulas.
    for multiplier in (1, 2):
        widths = {}
        for layer, planes, counts in (
            ('metal10', ('substrate', 'metal6', 'metal8', 'metal9'), (1, 2, 3)),
            ('metal9', ('substrate', 'metal6', 'metal8'), (1, 2)),
        ):
            width, gap = dimensions(rules, layer, multiplier)
            widths[layer] = width
            for plane in planes:
                env = environments.environment(layer, plane)[2]
                straight.append({
                    'layer': layer, 'return_plane': plane, 'width_nm': width, 'gap_nm': gap,
                    **parallel_coupons(env, width, gap, counts),
                })
        for plane in ('substrate', 'metal8'):
            crossings.append(crossover_coupons(stack, environments, plane, widths))
    checks = [row['sensitivity'] for case in straight for row in case['sections']]
    checks.extend(row['sensitivity'] for case in crossings
                  for row in case['slices_by_finite_trace'].values())
    return {
        'mesh_settings': {'default': MESHES, 'triplets': TRIPLET_MESHES},
        'limits_percent': {'mesh': MESH_LIMIT_PERCENT, 'domain': DOMAIN_LIMIT_PERCENT},
        'converged': is_converged(checks),
        'straight': straight,
        'crossovers': crossings,
    }


if __name__ == '__main__':
    report = run()
    print(json.dumps(report, indent=2, allow_nan=False))
    raise SystemExit(0 if report['converged'] else 1)
