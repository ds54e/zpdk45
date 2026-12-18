# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Evidence card for Tier-B and 27 degC BEOL ledgers. Exit: 0 PASS, 1 FAIL, 2 invalid input or INCONCLUSIVE."""
import argparse
from pathlib import Path
import sys

from checks.evidence_schema import validate_receipt
from generators.digital import zvariant_grid as grid
from tools.strict_io import canonical_json


def negative_controls():
    """Each deliberate fault must be refused for its own reason. The unmodified inputs must pass."""
    recipe, row = grid.generate_tierb_recipe(1), grid.reference_pex_row('metal1')
    grid.validate_tierb_recipe(recipe)
    grid.validate_beol_pex_rows([row])
    typ = row['by_corner']['typ:27c']
    hot = {**row['by_corner'], 'typ:27c': {**typ, 'temperature_c': 125.0, 'r_sq_ohm': typ['r_sq_ohm'] * 1.294}}
    controls, check, rows = [], grid.validate_tierb_recipe, grid.validate_beol_pex_rows
    for name, validate, faulty, reason in (
            ('off_grid_2p5nm_refused', check, {**recipe, 'dw_nm': 2.5}, 'off the 5 nm grid'),
            ('uncalibrated_l55nm_refused', check, {**recipe, 'drawn_l_nm': 55.0}, 'not calibrated'),
            ('uncalibrated_125c_tcr_refused', rows, [{**row, 'by_corner': hot}], 'Uncalibrated'),
            ('pitch_decoupling_refused', rows, [{**row, 'var_pitch_nm': row['var_pitch_nm'] + 10}], 'decoupled')):
        try:
            validate(faulty)
            observed = 'accepted'
        except ValueError as error:
            observed = str(error)
        controls.append(dict(control_id=name, expected=reason, observed=observed, passed=reason in observed))
    return controls


def zvariant_card(receipts_dir=None):
    """Certify harvested receipts, or without a directory test the engine on seeds 1 to 8 (no evidence rows)."""
    controls, failure = negative_controls(), None
    counts = dict(n_receipts=0, n_seeds_verified=0, n_pex_rows_verified=0, n_layers_covered=0)
    if receipts_dir is None:
        tuple(map(grid.validate_tierb_recipe, map(grid.generate_tierb_recipe, range(1, 9))))
        grid.validate_beol_pex_rows([grid.reference_pex_row(layer) for layer in grid.MIN_METAL_RULES])
        counts['n_seeds_verified'] = 8
    else:
        try:
            counts = grid.collect_zvariant_receipts(receipts_dir)
        except grid.EvidenceError as error:
            failure = str(error)
    rowless, unplaced = (counts.get(key, 0) for key in ('n_seeds_without_rows', 'n_seeds_without_origin'))
    broken = failure or not all(control['passed'] for control in controls)
    verdict = 'FAIL' if broken else 'INCONCLUSIVE' if rowless or unplaced else 'PASS'
    mode, unknown = 'defaults' if receipts_dir is None else 'replay', verdict == 'INCONCLUSIVE'
    probe = dict(probe_id='rerun-seed-ledgers', discriminates=['record not stored', 'run differs from the contract'],
                 measurement='Re-run the seeds and record their rows and wafer origin') if unknown else None
    return validate_receipt(dict(
        schema_version=1, case_id=f'zvariant-card-{mode}', domain='digital', verdict=verdict,
        summary=failure or (f'{mode}: {counts["n_seeds_verified"]} seeds, {counts["n_pex_rows_verified"]} extraction '
                            f'rows at {grid.TEMPERATURE_C} degC; seeds without rows {rowless}, without origin '
                            f'{unplaced}'),
        consumer_gate='v60-zvariant-tierb-and-pex',
        limit_ids=['limit.parasitic-extraction', 'limit.liberty-characterization'],
        metrics=dict(counts, approved_temperature_c=float(grid.TEMPERATURE_C), waveform_bytes_retained=0),
        levers=[] if verdict == 'PASS' else ['Regenerate the ledgers with the rows and wafer origin of every seed'],
        indistinguishable_candidates=['Required data used but not recorded', 'Other data used'] if unknown else [],
        next_best_probe=probe, negative_controls=controls))


def main(argv=None):  # No __main__ block: checks.run_all does not register this card.
    parser = argparse.ArgumentParser(prog='zvariant_card', description=__doc__)
    parser.add_argument('--receipts-dir', help='harvested .json and .json.gz receipts')
    parser.add_argument('--out', type=Path, help='output file in a directory of mode 0700')
    args = parser.parse_args(argv)
    try:
        data = canonical_json(record := zvariant_card(args.receipts_dir))
        grid.publish_private(args.out, data) if args.out else sys.stdout.write(data.decode())
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    return {'PASS': 0, 'FAIL': 1}.get(record['verdict'], 2)
