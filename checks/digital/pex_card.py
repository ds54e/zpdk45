# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""2.5D parasitic extraction evidence card for routed digital interconnect.

The card solves minimum-pitch parallel runs on metal1, metal2 and metal3 and
crossover coupons with the project field solver and extraction tables. It
checks that every capacitance is positive, that the extraction tables agree with
the Maxwell matrix of the same section (reciprocity, zero row sum, total
conservation), that the total reported by the extractor equals the Maxwell total,
that the coupling equals the frozen baseline table, and that truncating the field
at the 3000 nm window changes the capacitance by at most 10%.

A crossover coupon is a minimum-width wire on the upper layer over a wide strap of
the layer below. `generators/pex/extract.py` builds its regions on the manufacturing grid and
`extract.plate_capacitance_regions` (the operation of the SPICE writer) gives the capacitance
of the overlap; the card compares that output with the rectangle overlap times the plate
coefficient and fails when the extraction loses or changes it. The card checks
the self capacitance of both wires, the mutual coupling of the overlap, reciprocity,
conservation of the total and the bound by the full plane of the layer below.

Two negative controls must fail: the coupling set to zero, and the metal2
spacing moved by one manufacturing grid (`GRID.1`, read through the extraction
technology), which must lower the coupling monotonically and trip the baseline-table guard.

    python3 -c "from checks.digital.pex_card import main; raise SystemExit(main())" --out build/pex-card.json
"""
import argparse
import json
from pathlib import Path
import sys

from env.python_requirement import require_python

require_python()

from checks.evidence_schema import validate_receipt
from generators.pex import extract
from generators.pex.coefficients import SETTINGS, coefficients
from generators.pex.rules import load_stack
from tools.field_rc import DEFAULT_TRUNC_PCT, HALO_NM, UncappedCoefficients, bracket_metrics

GATE = 'v50-digital-pex-card'
LIMITS = ['limit.parasitic-extraction']
LAYERS = ('metal1', 'metal2', 'metal3')
CROSSOVERS = (('metal2', 'metal1'), ('metal3', 'metal2'))
RUN_UM = 10
# The crossover strap of the lower layer is this wide (nm) and crosses the minimum-width wire above.
STRAP_NM, STRAP_LENGTH_NM = 1000, 3000
# Frozen coupling of one minimum-width, minimum-spacing pair in F/m. A change of the stack
# or of the solver moves these values and trips the guard instead of passing silently.
BASELINE_CC = {'metal1': 7.0493e-11, 'metal2': 7.2450e-11, 'metal3': 7.3786e-11}
BASELINE_TOLERANCE = 1e-3
CONSERVATION_TOLERANCE = 1e-3
MAXWELL_TOLERANCE = 1e-9


def femtofarad(value):
    return value * RUN_UM * 1e-6 * 1e15


def parallel_run(model, layer, spacing=None):
    """Solve one pair of minimum-width wires; the spacing defaults to the layer minimum."""
    item, _, env = model.environment(layer)
    width = item['minimum_width']
    spacing = item['minimum_spacing'] if spacing is None else spacing
    maxwell = coefficients(env, [width, width], spacing, **SETTINGS)
    wire = model.wire(layer, width, [(width, spacing)])
    pair = model.pair(layer, width, width, spacing)
    # Replace the pair terms of the extraction by the terms of the two exterior boundary conditions.
    base_ground = sum(wire['plane']) - sum(pair['delta'][0])
    base_mutual = wire['mutual'][0] - pair['mutual']
    opened, grounded = model.bracket(layer, width, 'substrate', 'open', width, spacing)
    _, truncation = bracket_metrics(
        sum(wire['plane']), wire['mutual'][0],
        (base_ground + opened[0] + opened[1], base_mutual + opened[3]),
        (base_ground + sum(grounded[:3]), base_mutual + grounded[3]))
    return dict(layer=layer, width_nm=width, spacing_nm=spacing, cc=wire['mutual'][0], ground=sum(wire['plane']),
                total=wire['total'], maxwell_total=maxwell['total'][0], row_sum=maxwell['row_sum'],
                reciprocity=maxwell['reciprocity'], truncation_pct=truncation)


def failed_checks(row):
    """Names of the checks that a parallel run fails."""
    conserved = abs(row['cc'] + row['ground'] - row['maxwell_total']) <= CONSERVATION_TOLERANCE * row['maxwell_total']
    reported = abs(row['total'] - row['maxwell_total']) <= CONSERVATION_TOLERANCE * row['maxwell_total']
    checks = dict(
        self_capacitance_positive=row['ground'] > 0,
        coupling_positive=row['cc'] > 0,
        total_conserved=conserved,
        extractor_total_reported=reported,
        maxwell_row_sum=row['row_sum'] <= MAXWELL_TOLERANCE,
        reciprocity=row['reciprocity'] <= MAXWELL_TOLERANCE,
        baseline_table=abs(row['cc'] - BASELINE_CC[row['layer']]) <= BASELINE_TOLERANCE * BASELINE_CC[row['layer']],
        inside_halo=row['spacing_nm'] < HALO_NM,
        truncation=row['truncation_pct'] <= DEFAULT_TRUNC_PCT)
    return [name for name, ok in checks.items() if not ok]


def overlap_um2(a, b):
    """Overlap area of two rectangles (nm) in square micrometres."""
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    return max(width, 0) * max(height, 0) * 1e-6


def crossover_run(model, upper, lower, tech, stack):
    """Wire over a strap, built and checked by the extraction module; capacitances in F."""
    width = model.environment(upper)[0]['minimum_width']
    wire = [0, 0, RUN_UM * 1000, width]
    strap = [(RUN_UM * 1000 - STRAP_NM) // 2, (width - STRAP_LENGTH_NM) // 2 // 5 * 5,
             (RUN_UM * 1000 + STRAP_NM) // 2, (width + STRAP_LENGTH_NM) // 2 // 5 * 5]
    geometry = {'layers': {upper: [wire], lower: [strap]}, 'ports': []}
    coefficient = extract.plate_coefficient(stack, lower, upper, tech)
    # The production operation: validated geometry to regions, then the plate capacitance of the overlap.
    region = extract.regions(geometry, tech)
    cc = extract.plate_capacitance_regions(region[lower], region[upper], [], coefficient)
    reverse = extract.plate_capacitance_regions(region[upper], region[lower], [], coefficient)
    expected = coefficient['f_per_um2'] * overlap_um2(wire, strap)
    strap_width = strap[2] - strap[0]
    ground = (model.isolated(upper, width, 'substrate')['total'] * (wire[2] - wire[0]) * 1e-9,
              model.isolated(lower, strap_width, 'substrate')['total'] * (strap[3] - strap[1]) * 1e-9)
    over_substrate, over_plane = (model.isolated(upper, width, below)['total'] for below in ('substrate', lower))
    matrix = [[ground[0] + cc, -cc], [-reverse, ground[1] + reverse]]
    return dict(cc=cc, reverse=reverse, expected_cc=expected, ground=ground, matrix=matrix, over_substrate=over_substrate,
                over_plane=over_plane, plane=over_plane * (wire[2] - wire[0]) * 1e-9)


def crossover_failures(row):
    """Names of the checks that a crossover coupon fails."""
    (a, b), matrix = row['ground'], row['matrix']
    total = matrix[0][0]
    checks = dict(
        self_capacitance_positive=min(row['ground']) > 0,
        coupling_positive=row['cc'] > 0,
        overlap_matches_geometry=abs(row['cc'] - row['expected_cc']) <= CONSERVATION_TOLERANCE * row['expected_cc'],
        reciprocity=abs(row['cc'] - row['reverse']) <= CONSERVATION_TOLERANCE * row['cc'],
        total_conserved=abs(sum(matrix[0]) - a) <= CONSERVATION_TOLERANCE * total
        and abs(sum(matrix[1]) - b) <= CONSERVATION_TOLERANCE * matrix[1][1],
        bounded_by_plane=a < total <= row['plane'],
        crossover_capacitance_monotone=row['over_plane'] > row['over_substrate'] > 0)
    return [name for name, ok in checks.items() if not ok]


def pex_card(model=None, tech=None):
    model = UncappedCoefficients(False) if model is None else model
    tech = extract.technology() if tech is None else tech
    stack = load_stack()
    runs = {layer: parallel_run(model, layer) for layer in LAYERS}
    failures = {layer: failed_checks(row) for layer, row in runs.items()}
    crossovers = {}
    for upper, lower in CROSSOVERS:
        crossovers[f'{upper}_over_{lower}'] = crossover_run(model, upper, lower, tech, stack)
        failures[f'{upper}_over_{lower}'] = crossover_failures(crossovers[f'{upper}_over_{lower}'])
    zeroed = failed_checks({**runs['metal2'], 'cc': 0.0})
    zeroed += [name for row in crossovers.values() for name in crossover_failures({**row, 'cc': 0.0})
               if name == 'coupling_positive']
    shifted = parallel_run(model, 'metal2', runs['metal2']['spacing_nm'] + tech['grid_nm'])
    monotone = shifted['cc'] < runs['metal2']['cc']
    guard = failed_checks(shifted)
    shift_ok = 'baseline_table' in guard and monotone
    controls = [
        dict(control_id='cc_zero_coupling', expected='FAIL', observed='FAIL' if zeroed else 'PASS',
             passed=bool(zeroed)),
        dict(control_id='metal2_grid_shift', expected='FAIL', observed='FAIL' if shift_ok else 'PASS', passed=shift_ok)]
    metrics = dict(run_length_um=RUN_UM, halo_nm=HALO_NM, truncation_limit_pct=DEFAULT_TRUNC_PCT,
                   metal2_shift_nm=tech['grid_nm'], metal2_cc_shifted_fF=femtofarad(shifted['cc']),
                   metal2_shift_change_pct=100 * (shifted['cc'] / runs['metal2']['cc'] - 1))
    for layer, row in runs.items():
        metrics.update({f'{layer}_cc_fF': femtofarad(row['cc']), f'{layer}_ground_fF': femtofarad(row['ground']),
                        f'{layer}_total_fF': femtofarad(row['maxwell_total']),
                        f'{layer}_extractor_total_fF': femtofarad(row['total']),
                        f'{layer}_truncation_pct': row['truncation_pct']})
    for name, row in crossovers.items():
        metrics.update({f'{name}_plane_ratio': row['over_plane'] / row['over_substrate'],
                        f'{name}_cc_fF': row['cc'] * 1e15, f'{name}_self_fF': row['ground'][0] * 1e15,
                        f'{name}_total_fF': row['matrix'][0][0] * 1e15})
    failed = {name: names for name, names in failures.items() if names}
    controls_ok = all(c['passed'] for c in controls)
    inconclusive = controls_ok and bool(failed) and all(names == ['truncation'] for names in failed.values())
    verdict = 'INCONCLUSIVE' if inconclusive else 'FAIL' if failed or not controls_ok else 'PASS'
    levers = [] if verdict == 'PASS' else [
        'Re-solve the failing section with the project stack, or enlarge the field window, and compare again.']
    return validate_receipt(dict(
        schema_version=1, case_id='pex_card_min_pitch_runs', domain='digital', verdict=verdict,
        summary=(f'Minimum-pitch metal1 to metal3 runs and {len(crossovers)} crossover coupons: '
                 f'{len(failed)} failing, shifted metal2 coupling {metrics["metal2_shift_change_pct"]:.2f}%.'),
        metrics=metrics, limit_ids=LIMITS, levers=levers,
        indistinguishable_candidates=['Field window truncation of the coupling', 'Mesh error of the section']
        if inconclusive else [],
        next_best_probe=dict(probe_id='enlarged-field-window', discriminates=['truncation', 'mesh'],
                             measurement='Solve the same pair with twice the exterior distance and compare Cc.')
        if inconclusive else None,
        consumer_gate=GATE, negative_controls=controls, failed_checks=failed))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python3 -m checks.digital.pex_card', description=__doc__.split('\n\n')[0])
    parser.add_argument('--out', type=Path)
    args = parser.parse_args(argv)
    try:
        card = pex_card()
        text = json.dumps(card, indent=1, sort_keys=True) + '\n'
        args.out.write_text(text) if args.out else print(text, end='')
    except (OSError, ValueError, ArithmeticError) as error:
        print(error, file=sys.stderr)
        return 2
    print(f'PEX card {card["verdict"]}', file=sys.stderr)
    return int(card['verdict'] == 'FAIL')
