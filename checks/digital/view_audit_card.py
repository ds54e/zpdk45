# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Evidence card of the standard-cell cross-view audit; run by calling main(). Exit: 0 PASS, 1 not PASS, 2 bad input."""
import argparse
import sys

from checks.evidence_schema import validate_receipt
from generators.digital import view_audit as audit
from tools.strict_io import canonical_json


def _receipt(mode, passed, summary, counts, extra_metrics, levers, **extra):
    n_cells, checked, detected, expected, false = counts
    return validate_receipt({**dict(
        schema_version=1, case_id=f'view-audit-{mode}', domain='digital', consumer_gate='v60-view-audit-36defects',
        verdict='PASS' if passed else 'FAIL', summary=summary, evidence_mode=mode, levers=[] if passed else levers,
        limit_ids=['limit.standard-cells-and-technology-lef', 'limit.liberty-characterization'],
        metrics=dict(n_cells=n_cells, n_defects_checked=checked, detected_count=detected,
                     expected_detected_count=expected, false_positive_count=false, **extra_metrics),
        indistinguishable_candidates=[], next_best_probe=None, negative_controls=[
            dict(control_id='clean_views_zero_fp', expected=0, observed=false, passed=false == 0),
            dict(control_id='injected_defects_detected', expected=expected, observed=detected,
                 passed=detected == expected > 0)]), **extra})


def view_card(directory=None):
    """Audit built-in or supplied views; the negative controls always run on the built-in known-good views."""
    fixture, findings, checked, cells, unreferenced = audit.fixture_views(), [], set(), set(), []
    controls = audit.run_defect_controls(fixture)
    for label, views in ({'built-in': fixture} if directory is None else audit.load_views(directory)).items():
        result = audit.audit_views(views)
        findings += [dict(library=label, **f) for f in result['findings']]
        unreferenced += [] if directory is None else [f'{label}: {name}' for name in result['unreferenced']]
        checked |= {slug for slug in audit.SLUGS if result['applicable'][slug]}
        cells |= set().union(*(views[v] for v in audit.VIEWS))
    slugs, passed, extra = sorted({f['defect_slug'] for f in findings}), controls['passed'] and not findings, {}
    levers = [f'repair the views reported under {slug}' for slug in slugs] or ['repair the audit rules or its controls']
    if passed and unreferenced:  # timing that nothing was compared with is not passed
        passed, levers, doubt = False, ['audit under sealed library and cell names'], ['right timing', 'wrong timing']
        extra = dict(verdict='INCONCLUSIVE', indistinguishable_candidates=doubt,
                     next_best_probe=dict(probe_id='sealed-reference', measurement=levers[0], discriminates=doubt))
    return _receipt(
        'built-in-views' if directory is None else 'supplied-views', passed,
        f'{len(findings)} findings on {len(cells)} cells; {len(checked)} of {len(audit.SLUGS)} defect rules applied; '
        f'{len(unreferenced)} timing cells without a sealed reference; '
        f"controls detected {controls['detected']} of {controls['expected']} injections. {' '.join(slugs)}".strip(),
        (len(cells), len(checked), controls['detected'], controls['expected'], len(controls['false_positives'])),
        dict(finding_count=len(findings), unreferenced_cell_count=len(unreferenced), waveform_bytes_retained=0),
        levers, findings=findings, missing_timing_reference=unreferenced,
        defects_not_applicable=sorted(set(audit.SLUGS) - checked), **extra)


def receipt_card(directory, require_all=False):
    found = audit.collect_harvested_receipts(directory, require_all=require_all)
    covered, failures, missing = found['n_defects_covered'], found['failures'], found['missing_defects']
    return _receipt(
        'collected-receipts', found['verdict'] == 'PASS',
        f'receipts cover {covered} of {len(audit.SLUGS)} defects; {len(failures)} failed results',
        (found['n_cells'], covered, found['detected'], found['total'], found['false']),
        dict(waveform_bytes_retained=found['waveform'], missing_defect_count=len(missing)),
        failures or ['supply receipts for the missing defects'], failures=failures, missing_defects=missing)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--views-dir')
    source.add_argument('--receipts-dir')
    parser.add_argument('--out')
    parser.add_argument('--require-all-36', action='store_true', help='fail unless every defect has a receipt')
    args = parser.parse_args(argv)
    if args.require_all_36 and args.receipts_dir is None:
        parser.error('--require-all-36 needs --receipts-dir')
    try:
        record = (view_card(args.views_dir) if args.receipts_dir is None
                  else receipt_card(args.receipts_dir, args.require_all_36))
        if args.out is not None:
            audit.write_receipt(args.out, record)
        print(canonical_json(record).decode() if args.out is None else f"{record['verdict']}: {record['summary']}")
    except (ArithmeticError, AttributeError, LookupError, OSError, RecursionError, TypeError, ValueError) as error:
        print(f'view audit: {type(error).__name__}: {error}', file=sys.stderr)
        return 2
    return 0 if record['verdict'] == 'PASS' else 1
