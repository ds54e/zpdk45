# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
"""Audit one directory of standard-cell LEF, GDS, Liberty, CDL and Verilog views in a stated dialect.

The rules are those of generators.digital.view_audit. PASS also needs every rule that applied to detect a fault
injected into these views. INCONCLUSIVE: a rule missed its injected fault, or timing has no sealed reference
although the dialect requires one. UNSUPPORTED: the dialect or the views cannot be read.
"""
from dataclasses import fields
import hashlib
import os
import re
import struct
from tempfile import TemporaryDirectory

from generators.digital import view_audit as _audit
from generators.digital.view_audit import ViewDialect, ZPDK45_DIALECT
from generators.zprobe.schema import validate_receipt
from tools.strict_io import canonical_json, parse_strict_json, safe_path

EXIT_CODES = {'PASS': 0, 'INCONCLUSIVE': 0, 'FAIL': 1, 'UNSUPPORTED': 2}  # as the other Z-Probe audits
# A dialect from JSON states all of these: none is borrowed from ZPDK45.
REQUIRED = {'supplies', 'pg_types', 'power_rail', 'ground_rail', 'nmos_models', 'pmos_models', 'layers', 'grid_um',
            'cdl_rail_order'}  # a list: the order of the keys of a JSON object means nothing
PATH_DETAIL = re.compile(r'\A.*[/\\].*\Z', re.DOTALL)


def dialect_from_json(path_or_dict):
    """A ViewDialect from a JSON file or a dict with its field names; ValueError for a malformed one."""
    value = (parse_strict_json(_audit.read_file(path_or_dict), 'dialect')
             if isinstance(path_or_dict, (str, os.PathLike)) else path_or_dict)
    allowed = {f.name for f in fields(ViewDialect)} - {'polarity_fn', 'project_references'}
    _audit._require(isinstance(value, dict) and REQUIRED <= value.keys() <= allowed
                    and all(value[key] is not None for key in REQUIRED),
                    f'dialect: needs {sorted(REQUIRED)} and nothing outside {sorted(allowed)}')
    try:
        return ViewDialect(**value)
    except (AttributeError, TypeError, re.error) as error:
        raise ValueError(f'dialect: {error}') from error


def exit_code(receipt):
    return EXIT_CODES[receipt['verdict']]


def _receipt(verdict, summary, metrics, levers=(), controls=(), doubt=(), **extra):
    probe = dict(probe_id='independent-check', measurement=levers[0], discriminates=list(doubt)) if doubt else None
    record = validate_receipt(dict(schema_version=1, case_id='view-audit', domain='digital', verdict=verdict,
        summary=summary, metrics=dict(metrics, waveform_bytes_retained=0), levers=list(levers),
        negative_controls=list(controls), limit_ids=['limit.standard-cells-and-technology-lef',
        'limit.liberty-characterization'], indistinguishable_candidates=list(doubt), next_best_probe=probe,
        consumer_gate='v6.0 zprobe view-audit cross-view consistency', producer='view-audit', mode='measurement', **extra))
    return dict(record, sha256=hashlib.sha256(canonical_json(record)[:-1]).hexdigest())


def _judge(directory, dialect, dialect_id):
    inputs, root = [], safe_path(directory)
    if dialect is not None:
        dialect = dialect if isinstance(dialect, ViewDialect) else dialect_from_json(dialect)
        _audit._require(dialect is ZPDK45_DIALECT or type(dialect) is ViewDialect and dialect.polarity_fn is None,
                        'Only the built-in dialect may use a polarity callback')
        definition = {'polarity_fn': 'model-prefix'} if dialect is ZPDK45_DIALECT else {}
        definition.update((f.name, getattr(dialect, f.name)) for f in fields(dialect) if f.name != 'polarity_fn')
        for key in ('nmos_models', 'pmos_models', 'sealed_name_re'):
            definition[key] = (definition[key].pattern, definition[key].flags)
        definition['pg_types'] = {name: sorted(types) for name, types in dialect.pg_types.items()}
        inputs.append(('dialect.json', hashlib.sha256(canonical_json(definition)).hexdigest()))
    with TemporaryDirectory() as snapshot:
        for path in _audit.input_files(directory, ('.lef', '.gds', '.lib', '.cdl', '.v')):
            relative = path.relative_to(root)
            target, raw = safe_path(snapshot) / relative, _audit.read_file(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            inputs.append((relative.as_posix(), hashlib.sha256(raw).hexdigest()))
        libraries = _audit.load_views(snapshot, dialect=dialect)
    results = [(os.path.basename(label), views, _audit.audit_views(views)) for label, views in libraries.items()]
    findings = [{key: PATH_DETAIL.sub('<path omitted>', value) for key, value in dict(library=label, **f).items()}
                for label, _, r in results for f in r['findings']]
    unreferenced = [PATH_DETAIL.sub('<path omitted>', f'{label}: {name}')
                    for label, _, r in results for name in r['unreferenced']]
    applied = {slug for _, _, r in results for slug, cells in r['applicable'].items() if cells}
    runs = [] if findings else [  # an injection into views that already fail proves nothing
        _audit.run_defect_controls(views, [s for s, cells in r['applicable'].items() if cells]) for _, views, r in results]
    detected, expected = (sum(run[key] for run in runs) for key in ('detected', 'expected'))
    _audit._require(findings or expected, 'No defect controls measured')
    controls = [dict(control_id='injected_defects_detected', expected=expected, observed=detected,
                     passed=all(run['passed'] for run in runs))] if runs else []
    metrics = dict(n_cells=max(r['n_cells'] for _, _, r in results), n_libraries=len(results),
                   finding_count=len(findings), n_defect_rules_applied=len(applied & set(_audit.SLUGS)),
                   unreferenced_cell_count=len(unreferenced), injected_count=expected, detected_count=detected)
    summary = (f"{len(findings)} findings on {metrics['n_cells']} cells; {len(unreferenced)} timing cells compared "
               f'with no sealed reference; controls detected {detected} of {expected} injections')
    levers, doubt, verdict = [], (), 'PASS'
    if findings:
        slugs = sorted({f['defect_slug'] for f in findings})
        verdict, summary = 'FAIL', f"{summary}. {' '.join(slugs)}"
        levers = [f'repair the views reported under {slug}' for slug in slugs]
    elif detected != expected:
        verdict, doubt = 'INCONCLUSIVE', ('consistent views', 'a fault that a rule cannot see in these views')
        levers = ['check the rules that missed their injected fault by another tool']
    elif unreferenced and (dialect or ZPDK45_DIALECT).require_timing_reference:
        verdict, doubt = 'INCONCLUSIVE', ('right timing', 'wrong timing')
        levers = ['compare the timing tables with a trusted library, or state require_timing_reference false']
    return _receipt(verdict, summary, metrics, levers, controls, doubt, findings=findings,
                    dialect_id=dialect_id, input_sha256=hashlib.sha256(canonical_json(sorted(inputs))).hexdigest(),
                    missing_timing_reference=unreferenced, defects_not_applicable=sorted(set(_audit.SLUGS) - applied))


def audit_directory(directory, *, dialect=None, dialect_id=None, out=None):
    """The receipt for one view directory. dialect: a ViewDialect, a dict or JSON file for dialect_from_json, or
    None for ZPDK45. dialect_id is an ASCII identifier. With out, write in a mode 0700 directory."""
    if dialect_id is None:
        dialect_id = 'zpdk45' if dialect is None or dialect is ZPDK45_DIALECT else 'external'
    if type(dialect_id) is not str or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', dialect_id):
        dialect_id = None
    try:
        _audit._require(dialect_id, 'Invalid dialect identifier')
        record = _judge(directory, dialect, dialect_id)
    except (ArithmeticError, AttributeError, LookupError, OSError, RecursionError, StopIteration, TypeError,
            ValueError, struct.error) as error:
        record = _receipt('UNSUPPORTED', f"{type(error).__name__}: {PATH_DETAIL.sub('<path omitted>', str(error))}", {},
                          ['supply a well-formed dialect and the five views in the forms that the audit reads'],
                          dialect_id=dialect_id, input_sha256=None)
    if out is not None:
        _audit.write_receipt(out, record)
    return record
